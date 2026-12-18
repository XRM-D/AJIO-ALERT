# DMRX ALERT | bot.py | v53 · 18 Dec 2026 · 08:12 PM IST
import asyncio
import time
import csv
import html
import httpx
import inspect
import io
import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import hmac
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urlparse, urlsplit, urlunsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from webapp_views import get_history_data_json, prewarm_history_async, render_dashboard_page, render_history_page
import webapp_app
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ChatAction, ParseMode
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
    BotUser,
    add_activity_log,
    check_user_credit_limit,
    clear_activity_logs,
    get_or_create_bot_user,
    PriceSnapshot,
    Product,
    record_user_credits,
    SessionLocal,
    UserWatch,
    get_setting_int,
    get_setting_str,
    init_db,
    set_setting,
)
from multi_scraper import compare_product_across_stores, detect_platform, extract_all_supported_urls, extract_share_title_hint, fetch_any_product, get_platform_meta
from scraper import (
    _KEY_LAST_REMAINING,
    _KEY_EXPIRY,
    _normalize_expiry_date,
    DEFAULT_DELIVERY_FEE,
    DEFAULT_FREE_DELIVERY_MIN,
    DEFAULT_PLATFORM_FEE,
    LAST_RAW_DEBUG,
    _get_http_client,
    _upgrade_ajio_image_hd,
    add_cookie_profile,
    calculate_final_bill,
    check_all_scraperapi_credits,
    clear_cookies,
    extract_ajio_sku,
    fetch_ajio_product,
    is_product_out_of_stock,
    load_cookie_pool,
    mask_api_key,
    mask_proxy_label,
    parse_proxy_lines,
    test_all_proxies_ajio,
    remove_cookie_profile,
    search_ajio_products,
    set_active_cookie_profile,
)

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger("ajiopulse-bot")

from collections import deque as _deque

_RENDER_DEPLOY_START = datetime.now(timezone.utc)
_RENDER_LOG_BUF = _deque(maxlen=600)
_RENDER_LOG_LOCK = threading.Lock()


class _RenderLogRingHandler(logging.Handler):
    """Captures live Render stdout/logger lines for the current deploy in a bounded ring buffer."""
    def emit(self, record: logging.LogRecord) -> None:
        try:
            raw_msg = record.getMessage()
            if record.name.startswith("httpx") and record.levelno < logging.WARNING and "getUpdates" in raw_msg and "200 OK" in raw_msg:
                return
            msg = self.format(record)
            ts_utc = datetime.fromtimestamp(record.created, tz=timezone.utc)
            with _RENDER_LOG_LOCK:
                _RENDER_LOG_BUF.append({
                    "epoch": float(record.created),
                    "t": ts_utc.astimezone(IST).strftime("%d %b · %I:%M:%S %p").lstrip("0"),
                    "lvl": str(record.levelname or "INFO").upper(),
                    "name": str(record.name or "bot")[:26],
                    "msg": str(msg)[:420],
                })
        except Exception:
            pass


_ring_h = _RenderLogRingHandler()
_ring_h.setFormatter(logging.Formatter("%(message)s"))
logging.getLogger().addHandler(_ring_h)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_TELEGRAM_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0") or "0")
DEFAULT_CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "5"))
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "730"))
MAX_API_KEYS = 25
MAX_PROXIES = 100
LAST_PROXY_RESULTS: Dict[str, Dict[str, Any]] = {}
LAST_UI_MSGS: Dict[int, List[int]] = {}  # Tracks active UI messages per chat for clean auto-erase
ALERT_NOTIF_MSGS: set = set()  # Permanent (chat_id, msg_id) protection so alert notifications are NEVER edited or deleted
try:
    from zoneinfo import ZoneInfo as _ZoneInfo
    IST = _ZoneInfo("Asia/Kolkata")
except Exception:
    IST = timezone(timedelta(hours=5, minutes=30))

# ==================== TELEGRAM MINI-APP (WEBVIEW) HMAC SIGNING ====================
WEBAPP_BASE_URL = (
    os.getenv("WEBAPP_BASE_URL")
    or os.getenv("RENDER_EXTERNAL_URL")
    or ""
).strip().rstrip("/")
_RAW_WEBAPP_SECRET = (os.getenv("WEBAPP_HMAC_SECRET") or TELEGRAM_BOT_TOKEN or "dmrx-dev-fallback").encode("utf-8")
_WEBAPP_HMAC_KEY = hmac.new(b"dmrx-webapp-v1", _RAW_WEBAPP_SECRET, hashlib.sha256).digest()
_WEBAPP_SEM = threading.BoundedSemaphore(6)


def _sign_webapp_token(scope: str, entity_id: int) -> str:
    msg = f"{scope}:{int(entity_id)}".encode("utf-8")
    return hmac.new(_WEBAPP_HMAC_KEY, msg, hashlib.sha256).hexdigest()[:24]


def _verify_webapp_token(scope: str, entity_id: int, sig: str) -> bool:
    if not sig or len(sig.strip()) != 24:
        return False
    return hmac.compare_digest(_sign_webapp_token(scope, entity_id), sig.strip().lower())


def _build_history_url(product_id: int) -> Optional[str]:
    if not WEBAPP_BASE_URL.startswith("https://") or not product_id:
        return None
    sig = _sign_webapp_token("hist", product_id)
    return f"{WEBAPP_BASE_URL}/history?{urlencode({'pid': product_id, 'sig': sig})}"


def _build_dashboard_url(chat_id: int) -> Optional[str]:
    if not WEBAPP_BASE_URL.startswith("https://") or not chat_id:
        return None
    sig = _sign_webapp_token("dash", chat_id)
    return f"{WEBAPP_BASE_URL}/dashboard?{urlencode({'cid': chat_id, 'sig': sig})}"


def _build_app_url() -> Optional[str]:
    return f"{WEBAPP_BASE_URL}/app" if WEBAPP_BASE_URL.startswith("https://") else None


# ==================== SMART ALERT, QUIET HOURS, CIRCUIT BREAKER & AFFILIATE HELPERS ====================
DEFAULT_ALERT_COOLDOWN_MIN = 60
DEFAULT_COUPON_DROP_MIN_DELTA = 50
CIRCUIT_BACKOFF_HOURS = {3: 1, 4: 6}
_NON_DEADLINK_ERR_TOKENS = (
    "no api key", "scraperapi", "credit", "quota", "429", "rate limit", "too many requests"
)
WL_PAGE_SIZE = 8
AL_PAGE_SIZE = 8
_VALID_STORES = ("all", "ajio", "amazon", "flipkart", "myntra")


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if not dt:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _get_alert_cooldown_min(db) -> int:
    return max(5, get_setting_int(db, "alert_cooldown_min", DEFAULT_ALERT_COOLDOWN_MIN))


def _get_coupon_drop_min_delta(db) -> int:
    return max(1, get_setting_int(db, "coupon_drop_min_delta", DEFAULT_COUPON_DROP_MIN_DELTA))


def _is_quiet_hours_enabled(db) -> bool:
    return get_setting_str(db, "quiet_hours_enabled", "0") == "1"


def _is_in_ist_quiet_hours(db, now_utc: Optional[datetime] = None) -> bool:
    if not _is_quiet_hours_enabled(db):
        return False
    start_h = get_setting_int(db, "quiet_hours_start_ist", 1) % 24
    end_h = get_setting_int(db, "quiet_hours_end_ist", 7) % 24
    ist_hour = (now_utc or datetime.now(timezone.utc)).astimezone(IST).hour
    if start_h < end_h:
        return start_h <= ist_hour < end_h
    return ist_hour >= start_h or ist_hour < end_h


def _is_account_level_scrape_error(exc: Exception) -> bool:
    msg = str(exc or "").lower()
    return any(tok in msg for tok in _NON_DEADLINK_ERR_TOKENS)


def _wrap_affiliate_url(url: str, platform: str = "", db=None) -> str:
    """Optionally wraps outbound store URLs with Amazon tag, Flipkart affid, or custom affiliate template."""
    if not url or not url.startswith(("http://", "https://")):
        return url
    own_db = db is None
    sess = SessionLocal() if own_db else db
    try:
        if get_setting_str(sess, "aff_enabled", "0") != "1":
            return url
        plat = (platform or detect_platform(url) or "").lower()
        custom_tpl = get_setting_str(sess, "aff_custom_tpl", "")
        custom_stores = {x.strip().lower() for x in get_setting_str(sess, "aff_custom_stores", "ajio,myntra").split(",") if x.strip()}

        if custom_tpl and ("{url}" in custom_tpl or "{raw_url}" in custom_tpl) and ("all" in custom_stores or plat in custom_stores):
            if custom_tpl.startswith("https://"):
                return custom_tpl.replace("{url}", quote(url, safe="")).replace("{raw_url}", url)

        if plat == "amazon":
            amz_tag = get_setting_str(sess, "aff_amazon_tag", "")
            if amz_tag and "amzn.to" not in url.lower():
                parts_u = urlsplit(url)
                qs_list = [(k, v) for k, v in parse_qsl(parts_u.query, keep_blank_values=True) if k.lower() != "tag"]
                qs_list.append(("tag", amz_tag))
                return urlunsplit((parts_u.scheme, parts_u.netloc, parts_u.path, urlencode(qs_list), parts_u.fragment))

        if plat == "flipkart":
            fk_id = get_setting_str(sess, "aff_flipkart_id", "")
            if fk_id:
                parts_u = urlsplit(url)
                qs_list = [(k, v) for k, v in parse_qsl(parts_u.query, keep_blank_values=True) if k.lower() != "affid"]
                qs_list.append(("affid", fk_id))
                return urlunsplit((parts_u.scheme, parts_u.netloc, parts_u.path, urlencode(qs_list), parts_u.fragment))

        return url
    except Exception:
        return url
    finally:
        if own_db:
            sess.close()


async def _maybe_post_loot_deal(bot, db, prod: Product) -> bool:
    """Auto-posts verified >=60% OFF or All-Time Low in-stock deals to optional LOOT_CHANNEL_ID."""
    try:
        if get_setting_str(db, "loot_enabled", "0") != "1":
            return False
        ch_id = get_setting_str(db, "loot_channel_id", "").strip()
        if not ch_id:
            return False
        sizes = json.loads(prod.sizes_json or "[]")
        if is_product_out_of_stock(sizes):
            return False
        price = int(prod.current_price or 0)
        mrp = int(prod.mrp or 0)
        disc = int(prod.discount_pct or 0)
        if price <= 0 or getattr(prod, "pre_sale_hike", False):
            return False

        min_disc = get_setting_int(db, "loot_min_discount", 60)
        post_atl = get_setting_str(db, "loot_post_atl", "1") == "1"
        lmeta = getattr(prod, "_loot_meta", None) or {}
        is_true_atl = bool(lmeta.get("is_true_atl", False))
        if not (disc >= min_disc or (post_atl and is_true_atl)):
            return False

        now_utc = datetime.now(timezone.utc)
        cd_hrs = max(1, get_setting_int(db, "loot_cooldown_hrs", 12))
        last_at = _as_utc(getattr(prod, "last_loot_posted_at", None))
        last_p = int(getattr(prod, "last_loot_price", 0) or 0)
        if last_at and (now_utc - last_at) < timedelta(hours=cd_hrs):
            if not (last_p > 0 and price <= int(last_p * 0.95)):
                return False

        plat = (getattr(prod, "platform", "") or detect_platform(prod.url) or "ajio").lower()
        pm = get_platform_meta(plat)
        badge = "🏆 ALL-TIME LOW LOOT!" if is_true_atl else f"🚨 {disc}% OFF LOOT DEAL!"
        in_sz = [str(x.get("size") or "").strip() for x in sizes if x.get("in_stock") and str(x.get("size") or "").strip()]
        sz_line = f"📏 <b>Sizes:</b> <b>{html.escape(', '.join(in_sz[:8]))}</b>\n" if in_sz else ""
        cpn_line = (
            f"🎟️ <b>Best Code:</b> <code>{html.escape(prod.best_coupon_code)}</code> → <b>Final ₹{int(prod.final_payable or price):,}</b>\n"
            if getattr(prod, "best_coupon_code", "") and int(getattr(prod, "best_coupon_savings", 0) or 0) > 0
            else ""
        )
        mrp_s = f" <s>₹{mrp:,}</s>" if mrp > price else ""
        cap = (
            f"<b>{badge}</b>\n"
            f"<blockquote><b>{pm['icon']} {html.escape(pm['name'])} · {html.escape((prod.brand or '')[:40])}\n"
            f"🛍️ {html.escape((prod.title or '')[:120])}</b></blockquote>\n"
            f"💰 <b>Price: ₹{price:,}</b>{mrp_s} <b>({disc}% OFF)</b>\n"
            f"{cpn_line}{sz_line}"
        )[:1015]
        buy_u = _wrap_affiliate_url(prod.url, plat, db)
        kb = InlineKeyboardMarkup([[styled_btn(f"🛒 Grab on {pm['name']}", url=buy_u, style="success")]])
        img = prod.image_url or ""
        sent = False
        if img.startswith("http"):
            try:
                await bot.send_photo(chat_id=ch_id, photo=img, caption=cap, parse_mode=ParseMode.HTML, reply_markup=kb)
                sent = True
            except Exception:
                pass
        if not sent:
            await bot.send_message(chat_id=ch_id, text=cap, parse_mode=ParseMode.HTML, reply_markup=kb)
        prod.last_loot_posted_at = now_utc
        prod.last_loot_price = price
        db.commit()
        add_activity_log(db, event_type="LOOT_POST", status="ALERT", site_url=prod.url, product_title=f"{prod.brand} — {prod.title}"[:120], details=f"📢 Posted to {ch_id} (₹{price:,}, {disc}% OFF)", credits_used=0)
        return True
    except Exception as exc:
        logger.warning("Loot channel post skipped/failed: %s", exc)
        return False

# Interactive chat input states & runtime monitor telemetry
PENDING_INPUT: Dict[int, dict] = {}
PENDING_SIZE_PICK: Dict[Tuple[int, int, int], List[str]] = {}
_BG_SCRAPE_TASKS: set = set()
EXP_SEARCH_CACHE: Dict[int, dict] = {}
EXP_STOP_FLAGS: Dict[int, bool] = {}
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


def _progress_bar(remaining: int, total: int, width: int = 10) -> str:
    if total <= 0:
        return "░" * width + " 0%"
    ratio = max(0.0, min(1.0, remaining / total))
    filled = round(ratio * width)
    pct = int(round(ratio * 100))
    return ("█" * filled) + ("░" * (width - filled)) + f" {pct}%"


def styled_btn(
    text: str,
    callback_data: Optional[str] = None,
    url: Optional[str] = None,
    style: Optional[str] = None,
    copy_text: Optional[str] = None,
    icon_custom_emoji_id: Optional[str] = None,
    web_app_url: Optional[str] = None,
) -> InlineKeyboardButton:
    kwargs: Dict[str, Any] = {"text": text}
    api_kw: Dict[str, Any] = {}
    if web_app_url is not None:
        kwargs["web_app"] = WebAppInfo(url=str(web_app_url))
    elif copy_text is not None:
        api_kw["copy_text"] = {"text": str(copy_text)}
    elif callback_data is not None:
        kwargs["callback_data"] = callback_data
    elif url is not None:
        kwargs["url"] = url
    if style in ("primary", "success", "danger"):
        if _BTN_HAS_NATIVE_STYLE:
            kwargs["style"] = style
        else:
            api_kw["style"] = style
    if icon_custom_emoji_id:
        api_kw["icon_custom_emoji_id"] = str(icon_custom_emoji_id)
    if api_kw:
        kwargs["api_kwargs"] = api_kw
    return InlineKeyboardButton(**kwargs)


# ==================== CUSTOM BRAND LOGO EMOJIS & BOTTOM MENU BAR ====================
def _get_store_logos(db=None) -> Dict[str, str]:
    """Returns saved Telegram custom_emoji_id per platform: {'ajio': '...', 'amazon': '...', 'flipkart': '...', 'myntra': '...'}."""
    own = db is None
    sess = SessionLocal() if own else db
    try:
        raw = get_setting_str(sess, "store_logo_emoji_ids", "{}")
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}
    finally:
        if own:
            sess.close()


def _save_store_logo(db, platform: str, emoji_id: str) -> Dict[str, str]:
    logos = _get_store_logos(db)
    plat = (platform or "").strip().lower()
    if emoji_id:
        logos[plat] = str(emoji_id).strip()
    else:
        logos.pop(plat, None)
    set_setting(db, "store_logo_emoji_ids", json.dumps(logos))
    return logos


def _logo_id(platform: str, db=None) -> Optional[str]:
    logos = _get_store_logos(db)
    val = logos.get((platform or "ajio").lower(), "")
    return val or None


def _store_btn_label(platform: str, prefix: str = "", db=None) -> Tuple[str, Optional[str]]:
    """Returns (button_text, icon_custom_emoji_id). Omits fallback emoji when real custom logo is set."""
    pm = get_platform_meta(platform)
    eid = _logo_id(platform, db=db)
    if eid:
        lbl = f"{prefix}{pm['name']}".strip()
        return lbl, eid
    lbl = f"{pm['icon']} {prefix}{pm['name']}".strip()
    return lbl, None


def _ist_today_str() -> str:
    return datetime.now(IST).strftime("%Y-%m-%d")


def _get_admin_chat_id(db=None) -> int:
    if ADMIN_TELEGRAM_ID > 0:
        return ADMIN_TELEGRAM_ID
    own = db is None
    sess = SessionLocal() if own else db
    try:
        saved = get_setting_str(sess, "owner_chat_id", "")
        return int(saved) if saved.isdigit() else 0
    except Exception:
        return 0
    finally:
        if own:
            sess.close()


def _is_admin(chat_id: int) -> bool:
    if ADMIN_TELEGRAM_ID > 0:
        return chat_id == ADMIN_TELEGRAM_ID
    owner_id = _get_admin_chat_id()
    if owner_id > 0:
        return chat_id == owner_id
    return False


def bottom_reply_keyboard(chat_id: int = 0) -> ReplyKeyboardMarkup:
    """Role-aware persistent bottom navigation bar (admin buttons hidden from regular users)."""
    if chat_id and _is_admin(chat_id):
        rows = [
            [KeyboardButton("📦 Watchlist"), KeyboardButton("🔔 Alerts")],
            [KeyboardButton("👑 Admin Panel"), KeyboardButton("⚙️ Settings")],
            [KeyboardButton("📡 Live Status"), KeyboardButton("⚡ Check All Live")],
        ]
    else:
        rows = [
            [KeyboardButton("➕ Add Product"), KeyboardButton("📦 Watchlist")],
            [KeyboardButton("🔔 Alerts"), KeyboardButton("❓ Help")],
        ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


async def _ensure_access(
    chat_id,
    tg_user=None,
    context: Optional[ContextTypes.DEFAULT_TYPE] = None,
    reply_fn=None,
    is_start: bool = False,
) -> bool:
    """Multi-user access gate: supports both (chat_id, tg_user, context, ...) and (update, context)."""
    if isinstance(chat_id, Update):
        upd = chat_id
        context = tg_user if context is None else context
        chat_id = upd.effective_chat.id if upd.effective_chat else 0
        tg_user = upd.effective_user
        if reply_fn is None and getattr(upd, "message", None) is not None:
            reply_fn = upd.message.reply_text
    if not chat_id:
        return False
    uname = (getattr(tg_user, "username", "") or "").strip() if tg_user else ""
    fname = (
        " ".join(x for x in (getattr(tg_user, "first_name", "") or "", getattr(tg_user, "last_name", "") or "") if x).strip()
        if tg_user
        else ""
    )
    db = SessionLocal()
    try:
        # Lock first owner automatically if ADMIN_TELEGRAM_ID env is not configured
        if ADMIN_TELEGRAM_ID == 0 and _get_admin_chat_id(db) == 0:
            set_setting(db, "owner_chat_id", str(chat_id))
        admin_flag = _is_admin(chat_id)
        u, created = get_or_create_bot_user(
            db,
            chat_id=chat_id,
            username=uname,
            full_name=fname,
            is_admin=admin_flag,
        )
        if admin_flag or u.status == "allowed":
            return True

        admin_id = _get_admin_chat_id(db)
        if u.status == "blocked":
            if reply_fn:
                await reply_fn("<b>⛔ Access denied. Contact the bot admin.</b>", parse_mode=ParseMode.HTML)
            return False

        # Pending user: notify admin on first request (or /start)
        if created or is_start:
            if admin_id and admin_id != chat_id:
                disp_name = html.escape(fname or "Unknown")
                disp_un = f" (@{html.escape(uname)})" if uname else ""
                req_msg = (
                    "<b>🔔 NEW ACCESS REQUEST</b>\n"
                    f"<blockquote><b>"
                    f"Name: {disp_name}{disp_un}\n"
                    f"ID: <code>{chat_id}</code>"
                    f"</b></blockquote>"
                )
                req_kb = InlineKeyboardMarkup([[
                    styled_btn("✅ Allow", callback_data=f"adm:allow:{chat_id}", style="success"),
                    styled_btn("❌ Deny", callback_data=f"adm:deny:{chat_id}", style="danger"),
                ]])
                try:
                    await context.bot.send_message(
                        chat_id=admin_id,
                        text=req_msg,
                        parse_mode=ParseMode.HTML,
                        reply_markup=req_kb,
                    )
                except Exception:
                    pass
        if reply_fn:
            await reply_fn(
                "<b>⏳ Request sent. Waiting for admin approval.</b>",
                parse_mode=ParseMode.HTML,
            )
        return False
    finally:
        db.close()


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
def _hydrate_key_meta(db) -> None:
    raw_m = get_setting_str(db, "scraperapi_key_meta", "")
    if not raw_m:
        return
    try:
        meta = json.loads(raw_m)
        if isinstance(meta, dict):
            for k, info in meta.items():
                if not isinstance(info, dict):
                    continue
                if k not in _KEY_EXPIRY and info.get("exp"):
                    _KEY_EXPIRY[k] = str(info["exp"])
                if k not in _KEY_LAST_REMAINING and info.get("rem") is not None:
                    _KEY_LAST_REMAINING[k] = int(info["rem"])
    except Exception:
        pass


def _persist_key_meta(db, details_list: List[Dict[str, Any]]) -> None:
    try:
        raw_m = get_setting_str(db, "scraperapi_key_meta", "")
        meta = json.loads(raw_m) if raw_m else {}
        if not isinstance(meta, dict):
            meta = {}
        for d in details_list or []:
            k = str(d.get("key") or "").strip()
            if not k:
                continue
            exp_n = _normalize_expiry_date(d.get("expiry_raw") or "")
            rem_v = int(d.get("remaining") or 0) if d.get("ok") else 0
            _KEY_LAST_REMAINING[k] = rem_v
            if exp_n != "9999-99-99":
                _KEY_EXPIRY[k] = exp_n
            meta[k] = {"rem": rem_v, "exp": exp_n if exp_n != "9999-99-99" else meta.get(k, {}).get("exp", "9999-99-99")}
        set_setting(db, "scraperapi_key_meta", json.dumps(meta))
    except Exception:
        pass


def _get_scraperapi_keys(db) -> List[str]:
    _hydrate_key_meta(db)
    raw_list = get_setting_str(db, "scraperapi_keys_json", "")
    if raw_list:
        try:
            arr = json.loads(raw_list)
            if isinstance(arr, list):
                return [str(k).strip() for k in arr if str(k).strip()]
        except Exception:
            pass
    legacy = get_setting_str(db, "scraperapi_key", (os.getenv("SCRAPERAPI_KEY") or os.getenv("SCRAPER_API_KEY") or "")).strip()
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


def _load_key_meta(db) -> Dict[str, Dict[str, Any]]:
    raw = get_setting_str(db, "scraperapi_key_meta_json", "")
    if raw:
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def _save_key_meta(db, meta: Dict[str, Dict[str, Any]]) -> None:
    set_setting(db, "scraperapi_key_meta_json", json.dumps(meta))


def _sync_key_meta_timestamps(db, keys: List[str]) -> Dict[str, Dict[str, Any]]:
    meta = _load_key_meta(db)
    now_ts = int(time.time())
    changed = False
    for k in keys:
        mk = mask_api_key(k)
        if mk not in meta:
            meta[mk] = {"added_at": now_ts, "last_warn_ts": 0, "last_stage": ""}
            changed = True
    if changed:
        _save_key_meta(db, meta)
    return meta


def _evaluate_key_health_alerts(
    details: List[Dict[str, Any]], meta: Dict[str, Dict[str, Any]], now_ts: Optional[int] = None
) -> List[Dict[str, Any]]:
    """Checks each ScraperAPI key for expired/dead, low credits (<=500 or <=15%), or 7-day trial expiring soon (>=5.5 days)."""
    ts = int(now_ts if now_ts is not None else time.time())
    alerts: List[Dict[str, Any]] = []
    for info in (details or []):
        mk = str(info.get("masked") or mask_api_key(str(info.get("key") or "")))
        if not mk:
            continue
        m_rec = meta.setdefault(mk, {"added_at": ts, "last_warn_ts": 0, "last_stage": ""})
        added_at = int(m_rec.get("added_at") or ts)
        age_hrs = max(0.0, (ts - added_at) / 3600.0)
        rem_trial_hrs = max(0.0, (7.0 * 24.0) - age_hrs)
        ok = bool(info.get("ok"))
        rem = int(info.get("remaining") or 0)
        lim = int(info.get("limit") or 0)

        stage = ""
        reason = ""
        if not ok or (lim > 0 and rem <= 0):
            stage = "expired"
            reason = "🚨 Expired / 0 Credits"
        elif age_hrs >= 156.0:  # >= 6.5 days (< 12h left on 7-day trial)
            stage = "exp_12h"
            reason = f"⏰ Expiring in ~{max(1, int(round(rem_trial_hrs)))}h (7-day trial)"
        elif age_hrs >= 132.0:  # >= 5.5 days (~24-36h left on 7-day trial)
            stage = "exp_36h"
            reason = f"⏰ Expiring in ~{max(1, int(round(rem_trial_hrs)))}h (Day 6/7)"
        elif lim > 0 and (rem <= 500 or (rem / max(1, lim)) <= 0.15):
            stage = "low_credits"
            reason = f"⚠️ Low Credits ({rem:,}/{lim:,} left)"

        if not stage:
            continue

        last_ts = int(m_rec.get("last_warn_ts") or 0)
        last_stage = str(m_rec.get("last_stage") or "")
        # Re-alert immediately if stage worsened, otherwise wait 12 hours to avoid spam
        if stage == last_stage and (ts - last_ts) < 43200:
            continue

        m_rec["last_warn_ts"] = ts
        m_rec["last_stage"] = stage
        alerts.append({
            "masked": mk,
            "remaining": rem,
            "limit": lim,
            "rem_trial_hrs": int(round(rem_trial_hrs)),
            "stage": stage,
            "reason": reason,
        })
    return alerts


def _add_scraperapi_keys(db, new_keys: List[str]) -> Tuple[List[str], int]:
    existing = _get_scraperapi_keys(db)
    before = len(existing)
    merged = _save_scraperapi_keys(db, existing + new_keys)
    _sync_key_meta_timestamps(db, merged)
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




def _get_proxies(db) -> List[str]:
    raw = get_setting_str(db, "ajio_proxies_json", "")
    proxies: List[str] = []
    if raw:
        try:
            arr = json.loads(raw)
            if isinstance(arr, list):
                proxies = [str(x).strip() for x in arr if str(x).strip()]
        except Exception:
            pass
    env_p = os.getenv("PROXY_URL", "").strip()
    if env_p:
        for p in parse_proxy_lines(env_p):
            if p not in proxies:
                proxies.append(p)
    return proxies[:MAX_PROXIES]


def _save_proxies(db, proxies: List[str]) -> List[str]:
    clean: List[str] = []
    seen = set()
    for p in proxies:
        for u in parse_proxy_lines(p):
            if u not in seen:
                seen.add(u)
                clean.append(u)
    clean = clean[:MAX_PROXIES]
    set_setting(db, "ajio_proxies_json", json.dumps(clean))
    return clean


def _add_proxies(db, raw_text: str) -> Tuple[int, int]:
    existing = _get_proxies(db)
    new_list = parse_proxy_lines(raw_text)
    added = 0
    for p in new_list:
        if p not in existing and len(existing) < MAX_PROXIES:
            existing.append(p)
            added += 1
    saved = _save_proxies(db, existing)
    return added, len(saved)


def _remove_proxy(db, idx: int) -> Optional[str]:
    proxies = _get_proxies(db)
    if 0 <= idx < len(proxies):
        removed = proxies.pop(idx)
        _save_proxies(db, proxies)
        LAST_PROXY_RESULTS.pop(removed, None)
        return removed
    return None


def _clear_proxies(db) -> int:
    cnt = len(_get_proxies(db))
    set_setting(db, "ajio_proxies_json", "[]")
    LAST_PROXY_RESULTS.clear()
    return cnt


def _get_fee_config(db):
    return (
        get_setting_int(db, "delivery_fee", DEFAULT_DELIVERY_FEE),
        get_setting_int(db, "free_delivery_min", DEFAULT_FREE_DELIVERY_MIN),
        get_setting_int(db, "platform_fee", DEFAULT_PLATFORM_FEE),
    )


def _plat_fees(db, platform: str, url: str = "") -> Tuple[int, int, int]:
    eff = (platform or "").strip().lower()
    if url:
        det = detect_platform(url)
        if det and (not eff or eff == "ajio"):
            eff = det
    if (eff or "ajio") == "ajio":
        return _get_fee_config(db) if db is not None else (DEFAULT_DELIVERY_FEE, DEFAULT_FREE_DELIVERY_MIN, DEFAULT_PLATFORM_FEE)
    return 0, 0, 0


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


# ==================== HEALTH & TELEGRAM MINI-APP SERVER (ZERO-OOM) ====================
class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class _HealthHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(10)
        except Exception:
            pass

    def _send_bytes(self, status: int, body: bytes, content_type: str, extra_headers: Optional[Dict[str, str]] = None):
        use_gzip = "gzip" in (self.headers.get("Accept-Encoding") or "").lower() and len(body) > 1024
        payload = gzip.compress(body, compresslevel=5) if use_gzip else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def _api(self, method: str, name: str, body: dict):
        status, data = webapp_app.handle_api(method, name, body, self.headers.get("X-Init-Data") or "")
        self._send_bytes(
            status,
            json.dumps(data).encode("utf-8"),
            "application/json; charset=utf-8",
            {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not path.startswith("/api/") or not 0 < length <= webapp_app.MAX_BODY:
                raise ValueError("bad request")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("bad body")
        except Exception:
            self._send_bytes(400, b'{"error":"Bad request"}', "application/json")
            return
        self._api("POST", path[5:], body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        qs = parse_qs(parsed.query, keep_blank_values=False)

        if path in ("/", "/health"):
            self._send_bytes(200, b'{"status":"ok","service":"ajiopulse-telegram-bot"}', "application/json")
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if path == "/app":
            self._send_bytes(200, webapp_app.APP_HTML.encode("utf-8"), "text/html; charset=utf-8", {
                "Content-Security-Policy": (
                    "default-src 'none'; script-src 'unsafe-inline' https://telegram.org; "
                    "style-src 'unsafe-inline'; img-src https: data:; connect-src 'self'; "
                    "frame-ancestors https://web.telegram.org https://*.telegram.org;"
                ),
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            })
            return
        if path.startswith("/api/"):
            self._api("GET", path[5:], {k: (v[0] if len(v) == 1 else v) for k, v in qs.items()})
            return
        if path not in ("/history", "/history_data", "/dashboard"):
            self._send_bytes(404, b"Not Found", "text/plain; charset=utf-8")
            return

        if not _WEBAPP_SEM.acquire(timeout=2.0):
            self._send_bytes(503, b"Server busy, please retry.", "text/plain; charset=utf-8")
            return

        sec_headers = {
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'unsafe-inline' https://telegram.org; "
                "style-src 'unsafe-inline'; img-src https: data:; connect-src 'self'; "
                "frame-ancestors https://web.telegram.org https://*.telegram.org;"
            ),
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store, max-age=0",
        }
        db = SessionLocal()
        try:
            if path == "/history":
                pid = int((qs.get("pid") or ["0"])[0])
                sig = (qs.get("sig") or [""])[0]
                if pid <= 0 or not _verify_webapp_token("hist", pid, sig):
                    self._send_bytes(403, b"Invalid or expired link.", "text/plain; charset=utf-8", sec_headers)
                    return
                html_out = render_history_page(db, pid, wrap_url_fn=lambda u, pl: _wrap_affiliate_url(u, pl, db))
                if html_out is None:
                    self._send_bytes(404, b"Product not found.", "text/plain; charset=utf-8", sec_headers)
                    return
                self._send_bytes(200, html_out.encode("utf-8"), "text/html; charset=utf-8", sec_headers)
                return

            if path == "/history_data":
                pid = int((qs.get("pid") or ["0"])[0])
                sig = (qs.get("sig") or [""])[0]
                if pid <= 0 or not _verify_webapp_token("hist", pid, sig):
                    self._send_bytes(403, b'{"error":"Invalid or expired link."}', "application/json; charset=utf-8", sec_headers)
                    return
                data_out = get_history_data_json(db, pid)
                if data_out is None:
                    self._send_bytes(404, b'{"error":"Product not found."}', "application/json; charset=utf-8", sec_headers)
                    return
                self._send_bytes(200, json.dumps(data_out, separators=(",", ":"), ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", sec_headers)
                return

            if path == "/dashboard":
                cid = int((qs.get("cid") or ["0"])[0])
                sig = (qs.get("sig") or [""])[0]
                if cid == 0 or not _verify_webapp_token("dash", cid, sig):
                    self._send_bytes(403, b"Invalid or expired link.", "text/plain; charset=utf-8", sec_headers)
                    return
                user = db.query(BotUser).filter(BotUser.chat_id == cid).first()
                if not _is_admin(cid) and (not user or user.status != "allowed"):
                    self._send_bytes(403, b"Access denied.", "text/plain; charset=utf-8", sec_headers)
                    return
                html_out = render_dashboard_page(
                    db,
                    cid,
                    sign_hist_fn=lambda p_id: _sign_webapp_token("hist", p_id),
                    wrap_url_fn=lambda u, pl: _wrap_affiliate_url(u, pl, db),
                )
                self._send_bytes(200, html_out.encode("utf-8"), "text/html; charset=utf-8", sec_headers)
                return
        except ValueError:
            self._send_bytes(400, b"Bad request parameters.", "text/plain; charset=utf-8", sec_headers)
        except Exception:
            logger.exception("WebApp route error on %s", path)
            self._send_bytes(500, b"Internal error.", "text/plain; charset=utf-8", sec_headers)
        finally:
            db.close()
            _WEBAPP_SEM.release()

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = _ReusableThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    logger.info("Health & WebApp server listening on port %s (base=%s)", port, WEBAPP_BASE_URL or "unset")


async def run_key_health_monitor(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Proactively checks ScraperAPI keys every 6h and notifies Owner BEFORE 7-day trial expiry or 0 credits."""
    db = SessionLocal()
    try:
        keys = _get_scraperapi_keys(db)
        if not keys:
            return
        meta = _sync_key_meta_timestamps(db, keys)
        details = await check_all_scraperapi_credits(keys)
        alerts = _evaluate_key_health_alerts(details, meta)
        if not alerts:
            return
        _save_key_meta(db, meta)

        owner_ids: List[int] = []
        if ADMIN_TELEGRAM_ID:
            owner_ids.append(ADMIN_TELEGRAM_ID)
        else:
            oid = _get_admin_chat_id(db)
            if oid > 0:
                owner_ids.append(oid)
        if not owner_ids:
            return

        rows_h = []
        fb_lines = []
        for al in alerts:
            cr_txt = f"{al['remaining']:,}/{al['limit']:,}" if al["limit"] > 0 else "Dead"
            rows_h.append(
                f"<tr><td><b><code>{html.escape(al['masked'])}</code></b></td>"
                f"<td><b>{cr_txt}</b></td>"
                f"<td><b>{html.escape(al['reason'])}</b></td></tr>"
            )
            fb_lines.append(f"<b>• <code>{html.escape(al['masked'])}</code> — {cr_txt} · {html.escape(al['reason'])}</b>")

        rich = (
            "<p><b>⚠️ SCRAPERAPI KEY EXPIRY ALERT</b></p>"
            "<table>"
            "<tr><th><b>Key</b></th><th><b>Credits</b></th><th><b>Status</b></th></tr>"
            + "".join(rows_h) +
            "</table>"
            "<p><b>Add a fresh key before scraping pauses.</b></p>"
        )
        fb = (
            "<b>⚠️ SCRAPERAPI KEY EXPIRY ALERT</b>\n\n"
            "<blockquote>" + "\n".join(fb_lines) + "</blockquote>\n\n"
            "<b>Add a fresh key before scraping pauses.</b>"
        )
        kb = InlineKeyboardMarkup([
            [styled_btn("➕ Add New Key", callback_data="cfg:api_add", style="success"),
             styled_btn("🔑 Manage Keys", callback_data="cfg:api_menu", style="primary")],
        ])
        for oid in set(owner_ids):
            try:
                await _send_rich_html(context.bot, oid, rich, fb, reply_markup=kb)
            except Exception:
                pass
        add_activity_log(
            db,
            event_type="KEY_HEALTH",
            status="WARN",
            details=f"Notified owner for {len(alerts)} key(s): " + ", ".join(f"{a['masked']}({a['stage']})" for a in alerts),
            credits_used=0,
        )
    except Exception as exc:
        logger.warning("Key health monitor skipped: %s", exc)
    finally:
        db.close()


def start_monitor_ticker(app: Application) -> None:
    if not app.job_queue:
        return
    for job in app.job_queue.get_jobs_by_name("ajio_monitor"):
        job.schedule_removal()
    for job in app.job_queue.get_jobs_by_name("key_health_monitor"):
        job.schedule_removal()
    app.job_queue.run_repeating(
        run_scheduled_checks,
        interval=60,
        first=45,
        name="ajio_monitor",
    )
    app.job_queue.run_repeating(
        run_key_health_monitor,
        interval=21600,  # every 6 hours
        first=90,
        name="key_health_monitor",
    )
    logger.info("Started smart 1-min per-alert monitor ticker + 6h ScraperAPI key expiry monitor.")


# ==================== CORE SCRAPE & FORMATTERS ====================
_LAST_SCRAPE_SEC: Dict[int, float] = {}


async def upsert_and_scrape_product(db, url: str, chat_id: Optional[int] = None, trigger: str = "TRACK", title_hint: str = "", product_id: Optional[int] = None) -> Product:
    _t0_scrape = time.monotonic()
    sapi_keys = _get_scraperapi_keys(db)
    _prev_p_obj = db.query(Product).filter(Product.id == product_id).first() if product_id else None
    _prev_price_v = int(_prev_p_obj.current_price or 0) if _prev_p_obj else None
    _prev_cpns_v = None
    if _prev_p_obj and _prev_p_obj.coupons_json:
        try:
            _prev_cpns_v = json.loads(_prev_p_obj.coupons_json or "[]")
        except Exception:
            _prev_cpns_v = None
    _verify_cpns = not str(trigger or "").startswith("AUTO_")
    _force_ref = str(trigger or "").upper() in ("REFRESH", "CHECK_ALL", "TRACK")
    try:
        scraped = await fetch_any_product(
            url,
            scraperapi_keys=sapi_keys,
            proxies=_get_proxies(db),
            title_hint=title_hint,
            verify_coupons=_verify_cpns,
            prev_price=_prev_price_v,
            prev_coupons=_prev_cpns_v,
            force_refresh=_force_ref,
        )
    except Exception as exc:
        add_activity_log(
            db,
            event_type="ERROR",
            status="ERR",
            site_url=url,
            product_title=extract_ajio_sku(url),
            details=f"{trigger} failed: {str(exc)[:180]}",
            credits_used=0,
            chat_id=chat_id,
        )
        raise
    # --- ANTI-GLITCH DOUBLE-VERIFY GUARD (Prevents ScraperAPI stale/cached/wrong-price false alerts & chart corruption!) ---
    if (
        str(trigger or "").startswith("AUTO_")
        and _prev_p_obj is not None
        and _prev_price_v
        and _prev_price_v > 0
    ):
        _new_p_raw = int(scraped.get("current_price") or 0)
        _pct_jump = abs(_new_p_raw - _prev_price_v) / float(_prev_price_v) if _new_p_raw > 0 else 1.0
        _new_in_stk = [s for s in (scraped.get("sizes") or []) if s.get("in_stock")]
        _prev_sz_raw = []
        try:
            _prev_sz_raw = [s for s in json.loads(_prev_p_obj.sizes_json or "[]") if s.get("in_stock")]
        except Exception:
            pass
        _sudden_anom = (_pct_jump >= 0.18) or (bool(_prev_sz_raw) and not _new_in_stk)
        if _sudden_anom:
            try:
                _recheck = await fetch_any_product(
                    url,
                    scraperapi_keys=sapi_keys,
                    proxies=_get_proxies(db),
                    title_hint=title_hint,
                    verify_coupons=True,
                    prev_price=_prev_price_v,
                    prev_coupons=_prev_cpns_v,
                    force_refresh=True,
                )
                _rc_p = int(_recheck.get("current_price") or 0)
                if _rc_p > 0:
                    # Trust the fresh force_refresh recheck so a single glitched/cached proxy read NEVER saves wrong data!
                    if abs(_rc_p - _new_p_raw) > max(15, int(_prev_price_v * 0.05)):
                        logger.warning(
                            "Anti-glitch guard caught mismatch for %s: first=₹%s vs fresh=₹%s (prev=₹%s) — using fresh",
                            url[:60], _new_p_raw, _rc_p, _prev_price_v,
                        )
                    scraped = _recheck
            except Exception as _ag_exc:
                logger.debug("Anti-glitch recheck skipped: %s", _ag_exc)

    final_url = scraped.get("resolved_url") or url
    sku = scraped.get("sku") or extract_ajio_sku(final_url)
    now = datetime.now(timezone.utc)

    plat = (scraped.get("platform") or detect_platform(final_url) or "ajio").lower()
    delivery_cfg, free_min_cfg, platform_cfg = _plat_fees(db, plat)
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
    _md = scraped.get("myntra_mega_deal") if isinstance(scraped, dict) else None
    if plat == "myntra" and not (isinstance(_md, dict) and _md.get("found")):
        try:
            from myntra_coupons import get_myntra_coupon_data
            _md = await asyncio.wait_for(asyncio.to_thread(get_myntra_coupon_data, final_url or url), timeout=12.0)
            if _md and _md.get("found"):
                _mc_raw = json.loads(_md.get("coupons_json") or "[]")
                if _mc_raw:
                    coupons = [
                        {
                            "code": str(x.get("code") or "OFFER"),
                            "description": str(x.get("description") or ""),
                            "savings": int(x.get("savings") or 0),
                            "flat_discount": int(x.get("savings") or 0),
                            "max_saving": int(x.get("savings") or 0),
                            "best_price": max(0, price - int(x.get("savings") or 0)),
                            "min_purchase": 0,
                            "cart_verified": True,
                            "cart_eligible": True,
                            "cart_savings": int(x.get("savings") or 0),
                            "cart_shortfall": 0,
                        }
                        for x in _mc_raw
                        if str(x.get("code") or "").strip().upper() != "BANK"
                    ]
        except Exception as _bm_exc:
            logger.warning("Myntra coupon fetch failed in bot.py: %s", _bm_exc)
    if plat == "myntra" and isinstance(_md, dict) and _md.get("found"):
        if _md.get("best_coupon_code"):
            _csav = int(_md.get("best_coupon_savings") or 0)
            bill["best_coupon_code"] = str(_md["best_coupon_code"])
            bill["best_coupon_savings"] = _csav
            bill["final_payable"] = max(0, price - _csav + bill["delivery_fee"] + bill["platform_fee"])

    prod = None
    if product_id is not None:
        prod = db.query(Product).filter(Product.id == product_id).first()
    if not prod:
        prod = db.query(Product).filter(Product.sku == sku).first()
    if not prod:
        _url_cands = list({u for u in (final_url, url) if u})
        if _url_cands:
            prod = db.query(Product).filter(Product.url.in_(_url_cands)).first()
    if not prod:
        prod = Product(
            sku=sku,
            platform=plat,
            url=final_url,
            brand=scraped.get("brand", get_platform_meta(plat)["name"]),
            title=scraped.get("title", f"{get_platform_meta(plat)['name']} {sku}"),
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
            best_coupon_savings=int(bill.get("best_coupon_savings") or 0),
            in_stock_sizes=json.dumps(in_stock),
            recorded_at=now,
        )
    )
    db.flush()

    cutoff = now - timedelta(days=RETENTION_DAYS)
    db.query(PriceSnapshot).filter(
        PriceSnapshot.product_id == prod.id, PriceSnapshot.recorded_at < cutoff
    ).delete()

    def _snap_in_stock_raw(sz_raw) -> bool:
        try:
            arr = json.loads(sz_raw or "[]")
            return isinstance(arr, list) and len(arr) > 0
        except Exception:
            return False

    snap_rows = (
        db.query(PriceSnapshot.selling_price, PriceSnapshot.in_stock_sizes)
        .filter(PriceSnapshot.product_id == prod.id)
        .all()
    )
    in_stock_prices = [int(sp) for sp, sz_raw in snap_rows if int(sp or 0) > 0 and _snap_in_stock_raw(sz_raw)]
    all_prices = [int(sp) for sp, _ in snap_rows if int(sp or 0) > 0]
    prices = in_stock_prices or all_prices or [price]
    avg_p = int(round(sum(prices) / len(prices)))
    low_p = min(prices)
    high_p = max(prices)

    prod.url = final_url
    prod.platform = plat
    prod.brand = scraped.get("brand") or prod.brand
    prod.title = scraped.get("title") or prod.title
    prod.image_url = scraped.get("image_url") or prod.image_url
    prod.mrp = mrp
    prod.current_price = price
    # Auto-heal all_time_low / all_time_high from verified IN-STOCK snapshots (ignores fake OOS MRP spikes!)
    if in_stock_prices:
        prod.all_time_low = low_p
        prod.all_time_high = high_p
    else:
        prod.all_time_low = min(prod.all_time_low or low_p, low_p)
        prod.all_time_high = max(prod.all_time_high or high_p, high_p)
    prod.avg_price = avg_p
    prod.discount_pct = int(round(((mrp - price) / mrp) * 100)) if mrp > 0 else 0
    prod.coupons_json = json.dumps(coupons)
    prod.sizes_json = json.dumps(sizes)
    if scraped.get("color"):
        prod.color = str(scraped["color"])[:120]
    if scraped.get("colors"):
        prod.colors_json = json.dumps(scraped["colors"])
    if scraped.get("images"):
        prod.images_json = json.dumps(list(scraped["images"])[:12])
    prod.delivery_fee = bill["delivery_fee"]
    prod.platform_fee = bill["platform_fee"]
    prod.final_payable = bill["final_payable"]
    prod.best_coupon_code = bill["best_coupon_code"]
    prod.best_coupon_savings = bill["best_coupon_savings"]
    prod.pre_sale_hike = bool(in_stock) and price > int(avg_p * 1.12) and len(prices) >= 3
    prod.last_checked_at = now
    if getattr(prod, "consecutive_errors", 0) or getattr(prod, "circuit_paused", False) or getattr(prod, "circuit_open_until", None) is not None:
        prod.consecutive_errors = 0
        prod.last_error = ""
        prod.circuit_open_until = None
        prod.circuit_paused = False
    try:
        prewarm_history_async(final_url)
    except Exception:
        pass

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
    if chat_id is not None and cr_used > 0:
        record_user_credits(db, chat_id, cr_used, _ist_today_str())
    cr_rem = scraped.get("credits_remaining")
    cr_lim = scraped.get("credits_limit")
    visited = scraped.get("visited_url") or final_url
    method = scraped.get("fetch_method") or scraped.get("source") or "scraperapi"
    dur = scraped.get("duration_sec") or 0
    key_m = scraped.get("api_key_masked") or ""
    rem_txt = f" · Left: {cr_rem:,}/{cr_lim:,}" if (cr_rem is not None and cr_lim) else ""
    _cnote = str(scraped.get("credit_note") or "").strip()
    key_txt = f" · {_cnote}" if _cnote else (f" · Key {key_m}{rem_txt}" if key_m else "")
    if is_oos:
        det = f"⛔ Sold Out (0 sizes) · ({dur}s){key_txt}"
    else:
        cpn = f" · {bill['best_coupon_code']}" if bill.get("best_coupon_code") else ""
        det = f"Live ₹{price:,} · Bill ₹{bill['final_payable']:,}{cpn} · ({dur}s){key_txt}"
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
            chat_id=chat_id,
        )
    _LAST_SCRAPE_SEC[prod.id] = max(0.1, round(time.monotonic() - _t0_scrape, 1))
    # Sync discovered real colour name back into sibling colour products' colors_json
    try:
        _real_col = (getattr(prod, "color", "") or "").strip()
        if _real_col and not _real_col.lower().startswith("colour ") and _real_col.lower() not in ("image", "default", "current"):
            _p_cols = json.loads(getattr(prod, "colors_json", "[]") or "[]")
            _sib_skus = {str(c.get("sku") or "").strip() for c in _p_cols if isinstance(c, dict) and c.get("sku")}
            if _sib_skus:
                _sibs = db.query(Product).filter(Product.sku.in_(list(_sib_skus))).all()
                _dirty = False
                for _sp in _sibs:
                    _sc_list = json.loads(getattr(_sp, "colors_json", "[]") or "[]")
                    _changed = False
                    for _sc in _sc_list:
                        if isinstance(_sc, dict) and str(_sc.get("sku") or "").lower() == (prod.sku or "").lower():
                            if str(_sc.get("color") or "").strip() != _real_col:
                                _sc["color"] = _real_col[:40]
                                _changed = True
                    if _changed:
                        _sp.colors_json = json.dumps(_sc_list, ensure_ascii=False)
                        _dirty = True
                if _dirty:
                    db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    return prod


_BANNER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dmrx_banner.png")
_BANNER_FILE_ID: str = ""


def _ui_progress_bar(pct: float, width: int = 8) -> str:
    p = max(0.0, min(100.0, float(pct or 0.0)))
    filled = int(round((p / 100.0) * width))
    return ("▰" * filled) + ("▱" * (width - filled))


def _compute_deal_score(cur_p: int, mrp_p: int, avg_p: int, atl_p: int, pre_sale_hike: bool = False, is_oos: bool = False) -> Tuple[int, str]:
    """Returns (score_0_to_100, human_verdict_label)."""
    if is_oos or cur_p <= 0:
        return 0, "⛔ Sold Out"
    if pre_sale_hike:
        pct_hi = int(round(((cur_p - avg_p) * 100.0) / avg_p)) if avg_p > 0 else 15
        return 25, f"⚠️ Pre-Sale Hike (+{max(1, pct_hi)}% vs Avg)"
    if atl_p > 0 and cur_p <= atl_p:
        return 96, "🏆 All-Time Low · Best Time to Buy"
    score = 55
    if avg_p > 0:
        diff_pct = ((avg_p - cur_p) * 100.0) / float(avg_p)
        score += int(round(max(-25.0, min(35.0, diff_pct * 1.4))))
    if mrp_p > cur_p:
        disc = ((mrp_p - cur_p) * 100.0) / float(mrp_p)
        if disc >= 60:
            score += 12
        elif disc >= 40:
            score += 7
    score = max(10, min(99, score))
    if score >= 82:
        return score, "🔥 Great Deal · Below Avg"
    if score >= 62:
        return score, "✅ Good Price"
    if avg_p > 0 and cur_p > int(avg_p * 1.05):
        return score, "⏳ Above Average · Wait"
    return score, "⚖️ Fair Price"


def main_menu_caption(chat_id: int) -> Tuple[str, InlineKeyboardMarkup]:
    """Clean, high-contrast executive dashboard for the DMRX ALERT Home screen."""
    admin_flag = _is_admin(chat_id)
    db = SessionLocal()
    try:
        watch_count = db.query(UserWatch).filter(UserWatch.chat_id == chat_id).count()
        alert_count = db.query(Alert).filter(Alert.chat_id == chat_id, Alert.is_active == True).count()
        pending_count = db.query(BotUser).filter(BotUser.status == "pending").count() if admin_flag else 0
        _, used_today, daily_lim = check_user_credit_limit(db, chat_id, admin_flag, _ist_today_str())
        wv_on = webapp_app.is_webview_on(db, chat_id)
        qh_now = _is_in_ist_quiet_hours(db)
        interval_m = _get_interval_minutes(db)
    finally:
        db.close()

    status_bits = ["🟢 Live" if not qh_now else "🌙 Quiet Hours", f"⏱️ {interval_m}m"]
    if admin_flag and pending_count > 0:
        status_bits.append(f"⏳ {pending_count} Pending")
    elif not admin_flag and daily_lim > 0:
        status_bits.append(f"⚡ {used_today}/{daily_lim} Credits")

    card_lines = [
        f"📦 Watchlist: <b>{watch_count}</b>   ·   🔔 Active Alerts: <b>{alert_count}</b>",
        f"⚙️ Status: <b>{' · '.join(status_bits)}</b>",
        "🛍️ Stores: <b>Ajio · Myntra · Flipkart · Amazon</b>",
    ]
    caption = (
        "<b>⚡ DMRX ALERT · PRO</b>\n"
        "<i>Smart Indian Price, Stock &amp; Coupon Tracker</i>\n\n"
        f"<blockquote>{chr(10).join(card_lines)}</blockquote>\n\n"
        "<b>🔗 Paste any store link below (up to 25 at once) to track live.</b>"
    )
    return caption, main_menu_keyboard(chat_id, pending_count=pending_count, webview_on=wv_on)


async def _send_home_screen(bot, chat_id: int, clean_prev: bool = True) -> None:
    """Sends the DMRX ALERT dark-luxury hero banner with cached file_id (instant after first send)."""
    global _BANNER_FILE_ID
    caption, kb = main_menu_caption(chat_id)
    if clean_prev:
        _cleanup_ui_bg(bot, chat_id)
    if _BANNER_FILE_ID or os.path.exists(_BANNER_PATH):
        try:
            if _BANNER_FILE_ID:
                msg = await bot.send_photo(
                    chat_id=chat_id,
                    photo=_BANNER_FILE_ID,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
            else:
                with open(_BANNER_PATH, "rb") as bf:
                    msg = await bot.send_photo(
                        chat_id=chat_id,
                        photo=bf,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb,
                    )
                if getattr(msg, "photo", None):
                    _BANNER_FILE_ID = msg.photo[-1].file_id
            _track_ui_msg(chat_id, msg.message_id)
            return
        except Exception as exc:
            logger.debug("Banner photo send failed, falling back to text: %s", exc)
            _BANNER_FILE_ID = ""
    msg = await bot.send_message(chat_id=chat_id, text=caption, parse_mode=ParseMode.HTML, reply_markup=kb)
    _track_ui_msg(chat_id, msg.message_id)


def main_menu_rich_bundle(chat_id: int) -> Tuple[str, str, InlineKeyboardMarkup]:
    caption, kb = main_menu_caption(chat_id)
    return "", caption, kb


def main_menu_text(chat_id: int) -> str:
    caption, _ = main_menu_caption(chat_id)
    return caption


def main_menu_keyboard(chat_id: int = 0, pending_count: int = 0, webview_on: bool = False) -> InlineKeyboardMarkup:
    app_u = _build_app_url()
    dash_u = _build_dashboard_url(chat_id) if chat_id else None
    if chat_id and _is_admin(chat_id):
        adm_lbl = f"👑 Admin ({pending_count})" if pending_count > 0 else "👑 Admin"
        rows = []
        if app_u and webview_on:
            rows.append([
                styled_btn("🖥️ WEB", web_app_url=app_u, style="success"),
                styled_btn("➕ Track Product", callback_data="menu:add", style="success"),
            ])
        else:
            rows.append([styled_btn("➕ Track Product", callback_data="menu:add", style="success")])
        rows.extend([
            [styled_btn("📦 Watchlist", callback_data="menu:list", style="primary"),
             styled_btn("🔔 Alerts", callback_data="menu:alerts", style="primary")],
            [styled_btn("🛍️ Ajio Live Search", callback_data="exp:store:ajio", style="primary"),
             styled_btn("⚡ Refresh All", callback_data="menu:checknow", style="primary")],
            [styled_btn("📜 Logs & Analytics", callback_data="menu:logs", style="primary"),
             styled_btn(adm_lbl, callback_data="adm:dash", style="success" if pending_count > 0 else "primary")],
            [styled_btn("⚙️ Settings", callback_data="menu:settings", style="primary"),
             styled_btn("❓ Help", callback_data="menu:help", style="primary")],
        ])
    else:
        rows = []
        if app_u and webview_on:
            rows.append([
                styled_btn("🖥️ WEB", web_app_url=app_u, style="success"),
                styled_btn("➕ Track Product", callback_data="menu:add", style="success"),
            ])
        elif dash_u:
            rows.append([
                styled_btn("🖥️ WEB", web_app_url=dash_u, style="success"),
                styled_btn("➕ Track Product", callback_data="menu:add", style="success"),
            ])
        else:
            rows.append([styled_btn("➕ Track Product", callback_data="menu:add", style="success")])
        rows.extend([
            [styled_btn("📦 Watchlist", callback_data="menu:list", style="primary"),
             styled_btn("🔔 Alerts", callback_data="menu:alerts", style="primary")],
            [styled_btn("❓ Help", callback_data="menu:help", style="primary")],
        ])
    return InlineKeyboardMarkup(rows)



# ==================== EXPERIMENTAL: OWNER-ONLY AJIO LIVE SEARCH ====================
def _fmt_exp_range(min_p: int, max_p: int) -> str:
    if min_p <= 0 and max_p <= 0:
        return "Any Price"
    if min_p <= 0 and max_p > 0:
        return f"Under ₹{max_p:,}"
    if min_p > 0 and max_p <= 0:
        return f"Above ₹{min_p:,}"
    return f"₹{min_p:,} – ₹{max_p:,}"


def _parse_price_range_input(raw: str) -> Tuple[Optional[int], Optional[int]]:
    txt = (raw or "").strip().lower()
    if txt in ("any", "all", "0", "none"):
        return 0, 0
    nums = [int(x) for x in re.findall(r"\d+", txt.replace(",", ""))]
    if not nums:
        return None, None
    if len(nums) == 1:
        if any(w in txt for w in ("above", "min", "over", ">")):
            return nums[0], 0
        return 0, nums[0]
    lo, hi = nums[0], nums[1]
    if hi > 0 and lo > hi:
        lo, hi = hi, lo
    return lo, hi


def _render_exp_home_bundle() -> Tuple[str, str, InlineKeyboardMarkup]:
    rich = (
        "<p><b>🧪 EXPERIMENTAL  ·  OWNER LAB</b></p>"
        "<p><b>Live store keyword + price-range finder. Select a store to scan matching products with photos, prices, coupon offers &amp; direct links.</b></p>"
    )
    fb = (
        "<b>🧪 EXPERIMENTAL  ·  OWNER LAB</b>\n\n"
        "<b>Live store keyword + price-range finder. Select a store to scan matching products with photos, prices, coupon offers &amp; direct links.</b>"
    )
    kb = InlineKeyboardMarkup([
        [styled_btn("🛍️ Ajio Live Search", callback_data="exp:store:ajio", style="success")],
        [styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
    ])
    return rich, fb, kb


_FREE_SIZE_TOKENS = {
    "fs", "free", "freesize", "os", "onesize", "uni", "universal", "standard", "adjustable", "nosize",
}
_XL_ALIASES = {
    "2xl": "xxl", "3xl": "xxxl", "4xl": "xxxxl", "5xl": "xxxxxl", "6xl": "xxxxxxl",
}

def _normalize_size_token(s: str) -> str:
    t = re.sub(r"[^a-z0-9.]", "", (s or "").strip().lower()).strip(".")
    if t in _FREE_SIZE_TOKENS:
        return "freesize"
    if t in _XL_ALIASES:
        return _XL_ALIASES[t]
    for pref in ("uk", "ind", "in", "us", "eu"):
        if t.startswith(pref) and len(t) > len(pref) and t[len(pref)].isdigit():
            t = t[len(pref):]
            break
    if t.endswith(".0"):
        t = t[:-2]
    return t


def _parse_size_filter_input(raw: str) -> str:
    """Parses comma OR space-separated sizes cleanly while preserving multi-word sizes ('FREE SIZE', 'UK 8', 'SUPER KING', '5 FT')."""
    txt = re.sub(r"\s+", " ", (raw or "").strip())
    if not txt or txt.lower() in ("any", "all", "skip", "any size", "all sizes"):
        return ""
    protected = re.sub(r"\b(UK|US|IND|IN|EU)\s+(\d+(?:\.\d+)?)\b", r"\1_\2", txt, flags=re.I)
    protected = re.sub(r"\b(FREE|ONE)\s+(SIZE)\b", r"\1_\2", protected, flags=re.I)
    protected = re.sub(r"\b(SUPER)\s+(KING)\b", r"\1_\2", protected, flags=re.I)
    protected = re.sub(r"\b(\d+)\s+(FT)\b", r"\1_\2", protected, flags=re.I)
    protected = re.sub(r"\b(S/M|L/XL|XS/S|M/L)\b", lambda m: m.group(1).replace("/", "~"), protected, flags=re.I)
    raw_parts = [p.strip() for p in re.split(r"[\s,/|]+", protected) if p.strip()]
    clean: List[str] = []
    seen = set()
    for p in raw_parts[:10]:
        lbl = p.replace("_", " ").replace("~", "/").upper()
        if len(lbl) <= 14 and lbl not in seen:
            seen.add(lbl)
            clean.append(lbl)
    return ", ".join(clean)


def _size_matches_filter(in_stock_sizes: List[str], size_filter: str) -> bool:
    sf = (size_filter or "").strip()
    if not sf:
        return True
    parsed_sf = _parse_size_filter_input(sf)
    if not parsed_sf:
        return True
    wanted = {_normalize_size_token(x) for x in parsed_sf.split(",") if x.strip()}
    wanted.discard("")
    if not wanted:
        return True
    avail = {_normalize_size_token(s) for s in (in_stock_sizes or []) if s}
    return bool(wanted & avail)


EXP_SIZE_CATEGORIES: Dict[str, Dict[str, Any]] = {
    "footwear": {
        "icon": "👟", "label": "Footwear (UK/IND)",
        "sizes": ["UK 5", "UK 6", "UK 7", "UK 8", "UK 9", "UK 10", "UK 11", "UK 12"],
        "hint": "Tap one or more shoe sizes (or type <code>7 8 9</code>, <code>UK 7.5</code>).",
    },
    "apparel": {
        "icon": "👕", "label": "Clothes / Topwear",
        "sizes": ["XS", "S", "M", "L", "XL", "XXL", "3XL", "4XL"],
        "hint": "Tap one or more clothing sizes (or type <code>M L XL</code>, <code>39 40</code>).",
    },
    "waist": {
        "icon": "👖", "label": "Jeans & Bottoms",
        "sizes": ["26", "28", "30", "32", "34", "36", "38", "40", "42"],
        "hint": "Tap one or more waist sizes (or type <code>30 32 34</code>, <code>M L</code>).",
    },
    "headwear_acc": {
        "icon": "🧢", "label": "Caps / Accessories",
        "sizes": ["FREE SIZE", "ONE SIZE", "S/M", "L/XL", "M", "L"],
        "hint": "Most caps/beanies/accessories are Free Size — tap below or tap Any Size.",
    },
    "shirt_collar": {
        "icon": "👔", "label": "Formal Shirts / Blazers",
        "sizes": ["36", "38", "39", "40", "42", "44", "S", "M", "L", "XL"],
        "hint": "Tap collar/chest sizes (or type <code>39 40 42</code>).",
    },
    "kids": {
        "icon": "🧒", "label": "Kids Apparel (Age)",
        "sizes": ["0-6M", "6-12M", "1-2Y", "2-3Y", "4-5Y", "6-7Y", "8-9Y", "10-11Y", "12-13Y"],
        "hint": "Tap kids age sizes (or type <code>4-5Y 6-7Y</code>).",
    },
    "kids_footwear": {
        "icon": "👟", "label": "Kids Footwear",
        "sizes": ["UK 1", "UK 2", "UK 3", "UK 4", "UK 5", "C7", "C8", "C9", "C10"],
        "hint": "Tap kids shoe sizes (or type <code>UK 2 UK 3</code>, <code>C9</code>).",
    },
    "belt_glove_sock": {
        "icon": "🧤", "label": "Belts / Gloves / Socks",
        "sizes": ["FREE SIZE", "S", "M", "L", "XL", "30", "32", "34", "36"],
        "hint": "Tap belt waist or glove/sock sizes (or tap Free Size / Any Size).",
    },
    "innerwear_bra": {
        "icon": "👙", "label": "Innerwear / Lingerie",
        "sizes": ["32B", "32C", "34B", "34C", "36B", "36C", "38B", "S", "M", "L", "XL"],
        "hint": "Tap sizes (or type e.g. <code>34B 34C</code>, <code>M L</code>).",
    },
    "watch_jewel": {
        "icon": "⌚", "label": "Watches / Jewellery",
        "sizes": ["FREE SIZE", "38mm", "40mm", "42mm", "44mm", "46mm", "2-4", "2-6", "2-8"],
        "hint": "Tap dial/bangle size or Free Size (or tap Any Size).",
    },
    "bags_luggage": {
        "icon": "🎒", "label": "Bags / Luggage",
        "sizes": ["FREE SIZE", "SMALL", "MEDIUM", "LARGE", "55cm", "65cm", "75cm", "20L", "30L"],
        "hint": "Tap bag/trolley size or Free Size (or tap Any Size).",
    },
    "home_bed": {
        "icon": "🛏️", "label": "Home / Bedding",
        "sizes": ["SINGLE", "DOUBLE", "QUEEN", "KING", "SUPER KING", "FREE SIZE", "5 FT", "7 FT", "9 FT"],
        "hint": "Tap bedding/curtain size (or type e.g. <code>QUEEN KING</code>).",
    },
    "electronics": {
        "icon": "📱", "label": "Tech / Storage",
        "sizes": ["FREE SIZE", "64GB", "128GB", "256GB", "512GB", "1TB", "8GB", "16GB", "32GB"],
        "hint": "Tap storage/RAM variant or tap Any Size.",
    },
}


def _detect_exp_size_category(query: str) -> str:
    """Smart 13-category size detector covering Footwear, Caps/Beanies, Clothes, Jeans, Formal, Kids, Bags, Watches, Home, Tech, etc."""
    q = f" {(query or '').lower()} "
    is_kids = bool(re.search(r"\b(?:kid|kids|boy|boys|girl|girls|toddler|infant|baby|junior|newborn)\b", q))
    is_foot = bool(re.search(
        r"\b(?:shoe|shoes|sneaker|sneakers|trainer|trainers|runner|runners|loafer|loafers|boot|boots|"
        r"sandal|sandals|slipper|slippers|flip[\s-]?flop|flipflops|slider|sliders|slides|clog|clogs|crocs|"
        r"footwear|heel|heels|flat|flats|jutti|mojari|chappal|cleat|cleats|oxford|derby|brogue|mule|mules|espadrille|floater)\b",
        q,
    ))
    if is_kids and is_foot:
        return "kids_footwear"
    if is_foot:
        return "footwear"
    if re.search(
        r"\b(?:cap|caps|beanie|beanies|hat|hats|skull\s*cap|balaclava|beret|fedora|visor|headwear|"
        r"muffler|scarf|stole|shawl|dupatta|saree|sari|sunglass|sunglasses|eyewear|goggles|shades|"
        r"wallet|purse|card\s*holder|tie|bow\s*tie|bandana|umbrella|keychain|mask|perfume|deo|deodorant|lipstick|serum|cream|shampoo|trimmer)\b",
        q,
    ):
        return "headwear_acc"
    if re.search(r"\b(?:bra|bras|bralette|lingerie|sports\s*bra)\b", q):
        return "innerwear_bra"
    if re.search(r"\b(?:belt|belts|glove|gloves|mitten|mittens|sock|socks|helmet|knee\s*cap|wrist\s*band)\b", q):
        return "belt_glove_sock"
    if re.search(r"\b(?:watch|watches|smartwatch|bangle|bangles|bracelet|ring|rings|necklace|earring|earrings|chain|pendant|anklet|jewellery|jewelry|mangalsutra)\b", q):
        return "watch_jewel"
    if re.search(r"\b(?:bag|bags|backpack|backpacks|rucksack|suitcase|trolley|luggage|duffel|duffle|handbag|sling|tote|clutch|satchel|messenger|laptop\s*bag)\b", q):
        return "bags_luggage"
    if re.search(r"\b(?:bedsheet|bedsheets|bed\s*sheet|blanket|quilt|comforter|duvet|curtain|curtains|pillow|cushion|towel|rug|carpet|mat|mattress|bedcover|sofa\s*cover)\b", q):
        return "home_bed"
    if re.search(r"\b(?:phone|smartphone|mobile|laptop|tablet|ipad|ssd|pendrive|pen\s*drive|memory\s*card|ram|monitor|tv|headphone|earbud|earbuds|tws|charger|powerbank|speaker|mouse|keyboard|router)\b", q):
        return "electronics"
    if is_kids:
        return "kids"
    if re.search(
        r"\b(?:jean|jeans|trouser|trousers|pant|pants|chino|chinos|short|shorts|cargo|cargos|denim|capri|jogger|joggers|track\s*pant|trackpant|palazzo|legging|leggings|skirt|bermuda|boxer|boxers)\b",
        q,
    ):
        return "waist"
    if re.search(r"\b(?:formal\s+shirt|blazer|blazers|suit|suits|nehru\s+jacket|bandhgala|waistcoat|tuxedo)\b", q):
        return "shirt_collar"
    return "apparel"


def _render_exp_price_bundle(query: str) -> Tuple[str, str, InlineKeyboardMarkup]:
    q_esc = html.escape(query[:60])
    rich = (
        "<p><b>💰 AJIO LIVE SEARCH  ·  STEP 2/3</b></p>"
        "<table>"
        "<tr><th><b>Store</b></th><th><b>Search Query</b></th></tr>"
        f"<tr><td><b>Ajio</b></td><td><b>{q_esc}</b></td></tr>"
        "</table>"
        "<p><b>Pick a price range below or type custom range (e.g. 500-1500 or under 1200).</b></p>"
    )
    fb = (
        "<b>💰 AJIO LIVE SEARCH  ·  STEP 2/3</b>\n"
        f"<b>🔍 Query: {q_esc}</b>\n\n"
        "<b>Pick a price range below or type custom range (e.g. <code>500-1500</code> or <code>under 1200</code>).</b>"
    )
    kb = InlineKeyboardMarkup([
        [styled_btn("Under ₹400", callback_data="exp:pr:0:400", style="primary"),
         styled_btn("Under ₹500", callback_data="exp:pr:0:500", style="primary")],
        [styled_btn("Under ₹1,000", callback_data="exp:pr:0:1000", style="primary"),
         styled_btn("Under ₹1,500", callback_data="exp:pr:0:1500", style="primary")],
        [styled_btn("⚡ Any Price", callback_data="exp:pr:0:0", style="success")],
        [styled_btn("← Change Query", callback_data="exp:store:ajio", style="primary"),
         styled_btn("✕ Cancel", callback_data="cfg:cancel", style="danger")],
    ])
    return rich, fb, kb


def _render_exp_size_bundle(
    query: str,
    min_p: int,
    max_p: int,
    selected_sizes: Optional[List[str]] = None,
    size_cat_override: str = "",
) -> Tuple[str, str, InlineKeyboardMarkup]:
    q_esc = html.escape(query[:55])
    rng_esc = html.escape(_fmt_exp_range(min_p, max_p))
    cat = size_cat_override if size_cat_override in EXP_SIZE_CATEGORIES else _detect_exp_size_category(query)
    meta = EXP_SIZE_CATEGORIES.get(cat, EXP_SIZE_CATEGORIES["apparel"])
    cat_icon = meta["icon"]
    cat_label = meta["label"]
    sz_opts: List[str] = list(meta["sizes"])
    hint_fb = meta["hint"]
    hint_rich = re.sub(r"</?code>", "", hint_fb)

    sel_list = [s.strip().upper() for s in (selected_sizes or []) if s and s.strip()]
    sel_set = set(sel_list)
    sel_txt = html.escape(", ".join(sel_list)) if sel_list else "None (tap to multi-select)"

    rich = (
        f"<p><b>{cat_icon} AJIO LIVE SEARCH  ·  STEP 3/3</b></p>"
        "<table>"
        "<tr><th><b>Query</b></th><th><b>Price Range</b></th></tr>"
        f"<tr><td><b>{q_esc}</b></td><td><b>{rng_esc}</b></td></tr>"
        f"<tr><td><b>Size Type</b></td><td><b>{cat_icon} {html.escape(cat_label)}</b></td></tr>"
        f"<tr><td><b>Selected Sizes</b></td><td><b>📏 {sel_txt}</b></td></tr>"
        "</table>"
        f"<p><b>{hint_rich}</b></p>"
    )
    fb = (
        f"<b>{cat_icon} AJIO LIVE SEARCH  ·  STEP 3/3</b>\n"
        f"<b>🔍 Query: {q_esc}</b>\n"
        f"<b>🔥 Price: {rng_esc}</b>\n"
        f"<b>🧩 Size Chart: {cat_icon} {html.escape(cat_label)}</b>\n"
        f"<b>📏 Selected: {sel_txt}</b>\n\n"
        f"<b>{hint_fb}</b>"
    )
    rows = []
    # Use 3 columns for short labels (e.g. S/M/L, 28/30/32, UK 6/UK 7/UK 8), 2 columns for longer labels (FREE SIZE, SUPER KING)
    cols = 2 if any(len(x) >= 7 for x in sz_opts) else 3
    for i in range(0, len(sz_opts), cols):
        chunk = sz_opts[i : i + cols]
        r_btns = []
        for s_lbl in chunk:
            on = s_lbl.upper() in sel_set
            r_btns.append(
                styled_btn(
                    f"✅ {s_lbl}" if on else s_lbl,
                    callback_data=f"exp:sztog:{s_lbl}",
                    style="success" if on else "primary",
                )
            )
        rows.append(r_btns)

    if sel_list:
        lbl_go = f"🚀 Search ({', '.join(sel_list[:4])})"
        rows.append([styled_btn(lbl_go, callback_data="exp:szgo", style="success")])
        rows.append([
            styled_btn("⚡ Any Size", callback_data="exp:sz:ANY", style="primary"),
            styled_btn("🔄 Clear", callback_data="exp:szclr", style="danger"),
        ])
    else:
        rows.append([styled_btn("⚡ Any Size (Show All)", callback_data="exp:sz:ANY", style="success")])

    rows.append([styled_btn(f"🔄 Switch Size Type ({cat_label})", callback_data="exp:szcat", style="primary")])
    rows.append([
        styled_btn("← Change Price", callback_data="exp:reprice", style="primary"),
        styled_btn("✕ Cancel", callback_data="cfg:cancel", style="danger"),
    ])
    return rich, fb, InlineKeyboardMarkup(rows)


def _render_exp_size_cat_picker_bundle(query: str, current_cat: str) -> Tuple[str, str, InlineKeyboardMarkup]:
    q_esc = html.escape(query[:50])
    fb = (
        "<b>🧩 CHOOSE SIZE CHART TYPE</b>\n"
        f"<b>🔍 Query: {q_esc}</b>\n\n"
        "<b>Pick the exact category so you get matching platform sizes:</b>"
    )
    rich = (
        "<p><b>🧩 CHOOSE SIZE CHART TYPE</b></p>"
        f"<p><b>Query: {q_esc}</b> — Pick the category matching your product:</p>"
    )
    cat_keys = list(EXP_SIZE_CATEGORIES.keys())
    rows = []
    for i in range(0, len(cat_keys), 2):
        r_pair = []
        for ck in cat_keys[i : i + 2]:
            cm = EXP_SIZE_CATEGORIES[ck]
            on = (ck == current_cat)
            r_pair.append(
                styled_btn(
                    f"{'✅ ' if on else ''}{cm['icon']} {cm['label'][:18]}",
                    callback_data=f"exp:szcatset:{ck}",
                    style="success" if on else "primary",
                )
            )
        rows.append(r_pair)
    rows.append([styled_btn("← Back to Sizes", callback_data="exp:szcatback", style="primary")])
    return rich, fb, InlineKeyboardMarkup(rows)


def _get_filtered_exp_items(cache_obj: dict) -> List[dict]:
    """Applies active Brand multi-select, Coupon-Only toggle, and Sort order over all_items."""
    base = list(cache_obj.get("all_items") or cache_obj.get("items") or [])
    sel_brands = {b.strip().lower() for b in (cache_obj.get("selected_brands") or []) if b and b.strip()}
    if sel_brands:
        base = [it for it in base if str(it.get("brand") or "").strip().lower() in sel_brands]
    if cache_obj.get("coupon_only"):
        base = [it for it in base if int(it.get("coupon_savings") or 0) > 0 or bool(it.get("coupon_status"))]
    sm = str(cache_obj.get("sort_mode") or "prce-asc")
    if sm == "discount-desc":
        base.sort(key=lambda x: (-int(x.get("discount_pct") or 0), int(x.get("price") or 0)))
    elif sm == "prce-desc":
        base.sort(key=lambda x: -int(x.get("price") or 0))
    elif sm == "deal":
        base.sort(key=lambda x: (int(x.get("offer_price") or x.get("price") or 0), -int(x.get("discount_pct") or 0)))
    else:
        base.sort(key=lambda x: int(x.get("price") or 0))
    return base


def _render_exp_brand_picker_bundle(cache_obj: dict) -> Tuple[str, str, InlineKeyboardMarkup]:
    brands = cache_obj.get("brands") or []
    sel_list = [str(b) for b in (cache_obj.get("selected_brands") or [])]
    sel_low = {b.lower() for b in sel_list}
    sel_txt = html.escape(", ".join(sel_list)) if sel_list else "All Brands"
    q_esc = html.escape(str(cache_obj.get("query") or "")[:45])
    rich = (
        "<p><b>🏷️ FILTER BY AJIO BRANDS</b></p>"
        "<table>"
        "<tr><th><b>Query</b></th><th><b>Selected Brands</b></th></tr>"
        f"<tr><td><b>{q_esc}</b></td><td><b>{sel_txt}</b></td></tr>"
        "</table>"
        "<p><b>Tap one or multiple live Ajio brands below, then tap Apply.</b></p>"
    )
    fb = (
        "<b>🏷️ FILTER BY AJIO BRANDS</b>\n"
        f"<b>🔍 Query: {q_esc}</b>\n"
        f"<b>✅ Selected: {sel_txt}</b>\n\n"
        "<b>Tap one or multiple brands below, then tap Apply.</b>"
    )
    rows = []
    # Show up to 14 live brands in 2-column rows using index callback (safe against long brand names)
    shown = brands[:14]
    for i in range(0, len(shown), 2):
        r_pair = []
        for j in range(i, min(i + 2, len(shown))):
            b_obj = shown[j]
            bn = str(b_obj.get("name") or "")
            bc = int(b_obj.get("count") or 0)
            on = bn.lower() in sel_low
            lbl = f"{'✅ ' if on else ''}{bn[:16]} ({bc})"
            r_pair.append(styled_btn(lbl, callback_data=f"exp:btog:{j}", style="success" if on else "primary"))
        rows.append(r_pair)
    rows.append([
        styled_btn("✅ Apply Brands", callback_data="exp:bapply", style="success"),
        styled_btn("🔄 All Brands", callback_data="exp:bclr", style="danger"),
    ])
    rows.append([styled_btn("← Back to Results", callback_data="exp:bapply", style="primary")])
    return rich, fb, InlineKeyboardMarkup(rows)


def _render_exp_summary_bundle(cache_obj: dict) -> Tuple[str, str, InlineKeyboardMarkup]:
    query = str(cache_obj.get("query") or "")
    min_p = int(cache_obj.get("min_p") or 0)
    max_p = int(cache_obj.get("max_p") or 0)
    size_f = str(cache_obj.get("size_filter") or "").strip()
    size_lbl = size_f if size_f else "Any Size"
    sel_brands = cache_obj.get("selected_brands") or []
    brand_lbl = ", ".join(sel_brands[:3]) + (f" +{len(sel_brands)-3}" if len(sel_brands) > 3 else "") if sel_brands else "All Brands"
    avail_brands = cache_obj.get("brands") or []
    cpn_only = bool(cache_obj.get("coupon_only"))

    items = _get_filtered_exp_items(cache_obj)
    cache_obj["items"] = items
    scanned = int(cache_obj.get("total_scanned") or len(items))
    elapsed = float(cache_obj.get("elapsed_sec") or 0.0)
    rng_txt = _fmt_exp_range(min_p, max_p)
    n = len(items)

    sort_mode = str(cache_obj.get("sort_mode") or "prce-asc")
    sort_names = {
        "prce-asc": "💰 Low → High",
        "discount-desc": "🔥 Max Discount",
        "deal": "🎯 Best Offer Price",
        "prce-desc": "💎 High → Low",
    }
    sort_cycle = ["prce-asc", "discount-desc", "deal", "prce-desc"]
    cur_sort_name = sort_names.get(sort_mode, "💰 Low → High")
    next_sort = sort_cycle[(sort_cycle.index(sort_mode) + 1) % len(sort_cycle)] if sort_mode in sort_cycle else "discount-desc"

    if n > 0:
        lo_found = min(it["price"] for it in items)
        hi_found = max(it["price"] for it in items)
        price_span = f"₹{lo_found:,} – ₹{hi_found:,}"
        cpn_cnt = sum(1 for it in items if it.get("coupon_savings", 0) > 0 or it.get("coupon_status"))
    else:
        s_lo = int(cache_obj.get("scanned_min_price") or 0)
        s_hi = int(cache_obj.get("scanned_max_price") or 0)
        price_span = f"Catalog: ₹{s_lo:,} – ₹{s_hi:,}" if (s_lo > 0 and s_hi >= s_lo) else "None in range"
        cpn_cnt = 0

    rich = (
        "<p><b>🛍️ AJIO FINDER RESULTS</b></p>"
        "<table>"
        "<tr><th><b>Detail</b></th><th><b>Info</b></th></tr>"
        f"<tr><td><b>Query</b></td><td><b>{html.escape(query[:48])}</b></td></tr>"
        f"<tr><td><b>Price Range</b></td><td><b>{html.escape(rng_txt)}</b></td></tr>"
        f"<tr><td><b>Sizes</b></td><td><b>📏 {html.escape(size_lbl)}</b></td></tr>"
        f"<tr><td><b>Brands</b></td><td><b>🏷️ {html.escape(brand_lbl)}</b></td></tr>"
        f"<tr><td><b>Sort</b></td><td><b>{cur_sort_name}</b></td></tr>"
        f"<tr><td><b>Matched</b></td><td><b>{n} products (Scanned {scanned}" + (f" / {int(cache_obj.get('total_on_ajio') or 0):,} on Ajio" if int(cache_obj.get("total_on_ajio") or 0) > scanned else "") + ")</b></td></tr>"
        f"<tr><td><b>Prices / Offers</b></td><td><b>{price_span} · 🎟️ {cpn_cnt}</b></td></tr>"
        "</table>"
        f"<p><b>⚡ Completed in {elapsed:.1f}s · Filter Brands/Sort or tap Stream All.</b></p>"
    )
    _tot_aj = int(cache_obj.get("total_on_ajio") or 0)
    _tot_tag = f" of {_tot_aj:,} on Ajio" if _tot_aj > scanned else ""
    fb = (
        "<b>🛍️ AJIO FINDER RESULTS</b>\n"
        f"<b>🔍 Query: {html.escape(query[:48])}</b>\n"
        f"<b>💰 {html.escape(rng_txt)} · 📏 {html.escape(size_lbl)}</b>\n"
        f"<b>🏷️ Brands: {html.escape(brand_lbl)} · {cur_sort_name}</b>\n"
        f"<b>📦 Matched: {n} products (Scanned {scanned}{_tot_tag} · 🎟️ {cpn_cnt} offers · ⚡ {elapsed:.1f}s)</b>"
    )
    rows = []
    if n > 0:
        show_n = min(n, 20)
        lbl_all = f"⚡ Stream All ({n})" if n <= 20 else f"⚡ Stream First 20 (of {n})"
        rows.append([styled_btn(lbl_all, callback_data=f"exp:show:{show_n}:0", style="success")])
        row_s = []
        if n > 5:
            row_s.append(styled_btn("👁️ Stream 5", callback_data="exp:show:5:0", style="primary"))
        if avail_brands:
            b_btn_lbl = f"🏷️ Brands ({len(sel_brands)} sel)" if sel_brands else f"🏷️ Brands ({len(avail_brands)})"
            row_s.append(styled_btn(b_btn_lbl, callback_data="exp:brands", style="success" if sel_brands else "primary"))
        if row_s:
            rows.append(row_s)
    elif avail_brands:
        b_btn_lbl = f"🏷️ Brands ({len(sel_brands)} sel)" if sel_brands else f"🏷️ Brands ({len(avail_brands)})"
        rows.append([styled_btn(b_btn_lbl, callback_data="exp:brands", style="primary")])

    if cache_obj.get("has_more"):
        _rem_aj = max(0, int(cache_obj.get("total_on_ajio") or 0) - scanned)
        _more_lbl = f"📥 Load More ({_rem_aj:,} more on Ajio)" if _rem_aj > 0 else "📥 Load More Results"
        rows.append([styled_btn(_more_lbl, callback_data="exp:more", style="primary")])

    rows.append([
        styled_btn(f"🔀 {sort_names[next_sort]}", callback_data=f"exp:sort:{next_sort}", style="primary"),
        styled_btn("🎟️ Coupon Only: ON" if cpn_only else "🎟️ Coupon Only: OFF", callback_data="exp:cpnonly", style="success" if cpn_only else "primary"),
    ])
    rows.append([
        styled_btn("📏 Change Size", callback_data="exp:resize", style="primary"),
        styled_btn("💰 Change Price", callback_data="exp:reprice", style="primary"),
    ])
    rows.append([
        styled_btn("🔍 New Search", callback_data="exp:store:ajio", style="primary"),
        styled_btn("🏠 Home", callback_data="menu:home", style="primary"),
    ])
    return rich, fb, InlineKeyboardMarkup(rows)


async def _run_exp_ajio_search(bot, chat_id: int, query: str, min_p: int, max_p: int, status_msg, size_filter: str = "") -> None:
    t0 = time.monotonic()
    frames = [
        f"<b>⚡ ▰▱▱▱▱ 25% · Connecting to Ajio Search ({html.escape(query[:28])})…</b>",
        "<b>⚡ ▰▰▱▱▱ 50% · Fetching live Ajio catalog…</b>",
        f"<b>⚡ ▰▰▰▱▱ 75% · Filtering {_fmt_exp_range(min_p, max_p)} &amp; offers…</b>",
        "<b>⚡ ▰▰▰▰▱ 92% · Counting matches &amp; building cards…</b>",
    ]
    try:
        db = SessionLocal()
        try:
            keys = _get_scraperapi_keys(db)
            proxies = _get_proxies(db)
        finally:
            db.close()

        res = await _run_with_spinner(
            bot,
            chat_id,
            status_msg,
            frames,
            asyncio.wait_for(
                search_ajio_products(
                    **{
                        k: v for k, v in dict(
                            query=query,
                            min_price=min_p,
                            max_price=max_p,
                            page_size=45,
                            scraperapi_keys=keys,
                            proxies=proxies,
                            start_page=0,
                            max_pages=3,
                        ).items()
                        if k in inspect.signature(search_ajio_products).parameters
                    }
                ),
                timeout=45.0,
            ),
        )
        elapsed = round(time.monotonic() - t0, 1)
        cache_obj = {
            "store": "ajio",
            "query": query,
            "min_p": min_p,
            "max_p": max_p,
            "size_filter": (size_filter or "").strip(),
            "all_items": list(res.get("items") or []),
            "items": list(res.get("items") or []),
            "brands": list(res.get("brands") or []),
            "selected_brands": [],
            "coupon_only": False,
            "sort_mode": "prce-asc",
            "total_scanned": res.get("total_scanned") or 0,
            "total_on_ajio": res.get("total_on_ajio") or 0,
            "scanned_min_price": int(res.get("scanned_min_price") or 0),
            "scanned_max_price": int(res.get("scanned_max_price") or 0),
            "elapsed_sec": elapsed,
            "credits_used": int(res.get("credits_used") or 0),
            "next_page": int(res.get("next_page") or 1),
            "has_more": bool(res.get("has_more")),
        }
        EXP_SEARCH_CACHE[chat_id] = cache_obj

        ldb = SessionLocal()
        try:
            if cache_obj["credits_used"] > 0:
                record_user_credits(ldb, chat_id, cache_obj["credits_used"], _ist_today_str())
            add_activity_log(
                ldb,
                event_type="EXP_SEARCH",
                status="OK",
                site_url=res.get("search_url", "https://www.ajio.com/api/search"),
                product_title=f"Ajio Search: {query}"[:120],
                details=f"Found {len(cache_obj['items'])}/{cache_obj['total_scanned']} ({_fmt_exp_range(min_p, max_p)}) via {res.get('source', 'ajio')}",
                credits_used=cache_obj["credits_used"],
                chat_id=chat_id,
            )
        finally:
            ldb.close()

        rich_h, fb_h, kb = _render_exp_summary_bundle(cache_obj)
        await _edit_rich_html(status_msg, rich_h, fb_h, kb)
    except Exception as exc:
        logger.warning("Experimental Ajio search failed: %s", exc)
        await _edit_card(
            status_msg,
            f"<b>❌ Ajio Search failed: {html.escape(str(exc)[:200])}</b>",
            InlineKeyboardMarkup([
                [styled_btn("🔍 Try Again", callback_data="exp:store:ajio", style="primary"),
                 styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
            ]),
        )


async def _send_exp_product_batch(bot, chat_id: int, cache_obj: dict, start_idx: int, count: int) -> None:
    t0_batch = time.monotonic()
    EXP_STOP_FLAGS[chat_id] = False
    items = cache_obj.get("items") or []
    size_f = str(cache_obj.get("size_filter") or "").strip()
    total = len(items)
    end_idx = min(total, start_idx + max(1, min(count, 20)))
    batch = list(enumerate(items[start_idx:end_idx], start=start_idx))

    prep_msg = None
    sz_note = f" · Size {html.escape(size_f)}" if size_f else ""
    try:
        prep_msg = await bot.send_message(
            chat_id=chat_id,
            text=f"<b>⚡ Streaming {len(batch)} product(s) live{sz_note} (real sizes + cart-accurate coupons)…</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[styled_btn("⏹️ Stop Stream", callback_data="exp:stop", style="danger")]]),
        )
    except Exception:
        pass

    edb = SessionLocal()
    try:
        keys = _get_scraperapi_keys(edb)
        proxies = _get_proxies(edb)
        d_cfg, free_min_cfg, p_cfg = _plat_fees(edb, "ajio", "https://www.ajio.com/")
    finally:
        edb.close()

    sem = asyncio.Semaphore(8)
    send_lock = asyncio.Lock()
    sent_count = 0
    skipped_size_count = 0
    prep_deleted = False

    async def _enrich_with_retry(idx: int, it: dict) -> Tuple[int, dict]:
        if it.get("_enriched"):
            return idx, it
        async with sem:
            if EXP_STOP_FLAGS.get(chat_id):
                return idx, it
            for attempt in range(2):
                try:
                    live = await asyncio.wait_for(
                        fetch_ajio_product(it["url"], scraperapi_keys=keys, proxies=proxies, verify_cart=False),
                        timeout=14.0 if attempt == 0 else 18.0,
                    )
                    if isinstance(live, dict) and int(live.get("current_price") or 0) > 0:
                        live_price = int(live["current_price"])
                        live_coupons = live.get("coupons") or []
                        live_sizes = live.get("sizes") or []
                        live_colors = live.get("colors") or []
                        bill = calculate_final_bill(live_price, live_coupons, d_cfg, free_min_cfg, p_cfg)
                        it["price"] = live_price
                        it["best_coupon_code"] = bill.get("best_coupon_code", "")
                        it["best_coupon_savings"] = int(bill.get("best_coupon_savings") or 0)
                        it["platform_fee"] = int(bill.get("platform_fee") or p_cfg)
                        it["final_payable"] = int(bill.get("final_payable") or (live_price + p_cfg))
                        it["in_stock_sizes"] = [str(s.get("size")) for s in live_sizes if s.get("in_stock") and s.get("size")]
                        it["all_sizes_count"] = len(live_sizes)
                        clean_c = str(live.get("color") or it.get("color") or "").strip()
                        if not clean_c and "_" in str(it.get("sku") or ""):
                            clean_c = str(it["sku"]).split("_", 1)[1]
                        if "_" in clean_c and clean_c.split("_", 1)[0].isdigit():
                            clean_c = clean_c.split("_", 1)[1]
                        it["color"] = clean_c.replace("-", " ").strip().title() if clean_c else ""
                        it["colors_count"] = len(live_colors)
                        if live.get("image_url"):
                            it["image_url"] = _upgrade_ajio_image_hd(live["image_url"])
                        it["_enriched"] = True
                        break
                except Exception:
                    if attempt == 0:
                        await asyncio.sleep(0.4)
        return idx, it

    async def _deliver_card(idx: int, it: dict) -> None:
        nonlocal sent_count, skipped_size_count, prep_deleted
        if EXP_STOP_FLAGS.get(chat_id):
            return
        if size_f:
            if not it.get("_enriched") or not _size_matches_filter(it.get("in_stock_sizes") or [], size_f):
                skipped_size_count += 1
                return

        price = int(it.get("price") or 0)
        plat_fee = int(it.get("platform_fee") if it.get("platform_fee") is not None else p_cfg)
        c_code = str(it.get("best_coupon_code") or "").strip()
        c_sav = int(it.get("best_coupon_savings") or 0)

        if it.get("_enriched"):
            final_pay = int(it.get("final_payable") or (max(0, price - c_sav) + plat_fee))
        else:
            off_p = int(it.get("offer_price") or 0)
            c_sav = int(it.get("coupon_savings") or 0)
            final_pay = (off_p + plat_fee) if (0 < off_p < price) else (price + plat_fee)

        col_txt = str(it.get("color") or "").strip()
        if not col_txt and "_" in str(it.get("sku") or ""):
            col_txt = str(it["sku"]).split("_", 1)[1]
        if "_" in col_txt and col_txt.split("_", 1)[0].isdigit():
            col_txt = col_txt.split("_", 1)[1]
        col_txt = col_txt.replace("-", " ").strip().title() if col_txt else "Default"
        col_cnt = int(it.get("colors_count") or 0)
        extra_col = f" (+{col_cnt - 1} more)" if col_cnt > 1 else ""

        rec_lines = [f"<b>Price:  ₹{price:,}</b>"]
        if c_code and c_sav > 0:
            rec_lines.append(f"<b>Coupon:  <code>{html.escape(c_code)}</code> (-₹{c_sav:,})</b>")
        elif c_sav > 0:
            rec_lines.append(f"<b>Coupon:  Save ₹{c_sav:,}</b>")
        if plat_fee > 0:
            rec_lines.append(f"<b>Platform Fee:  ₹{plat_fee:,}</b>")
        rec_lines.append(f"<b>Final Payable:  ₹{final_pay:,} ✅</b>")

        in_sz = it.get("in_stock_sizes") or []
        if it.get("_enriched"):
            if in_sz:
                if size_f:
                    disp_sz = [f"{s} ✅" if _size_matches_filter([s], size_f) else s for s in in_sz[:8]]
                else:
                    disp_sz = in_sz[:8]
                sz_line = f"<b>🟢 Sizes:  {html.escape(', '.join(disp_sz))}</b>"
            else:
                sz_line = "<b>⛔ Sizes: Sold Out</b>"
        else:
            sz_line = "<b>📏 Sizes:  Tap Full Card to check</b>"

        col_line = f"<b>🎨 Colour:  {html.escape(col_txt)}{extra_col}</b>"

        disc_p = int(it.get("discount_pct") or 0)
        steal_tag = " 🔥 STEAL DEAL" if (disc_p >= 65 or (price > 0 and c_sav >= int(price * 0.25))) else ""
        cap = (
            f"<b>⚡ {html.escape(it['brand'].upper())} · {html.escape(it['title'][:54])}  [{idx + 1}/{total}]{steal_tag}</b>\n\n"
            f"<blockquote>" + "\n".join(rec_lines) + "</blockquote>\n\n"
            f"{sz_line}\n"
            f"{col_line}"
        )
        kb = InlineKeyboardMarkup([
            [styled_btn("🛒 Open on Ajio", url=it["url"], style="success"),
             styled_btn("🔍 Full Card", callback_data=f"exp:insp:{idx}", style="primary")],
            [styled_btn("📌 Quick Track", callback_data=f"exp:track:{idx}", style="primary")],
        ])

        img_u = str(it.get("image_url") or "").strip()
        async with send_lock:
            if EXP_STOP_FLAGS.get(chat_id):
                return
            if prep_msg and not prep_deleted:
                prep_deleted = True
                try:
                    await prep_msg.delete()
                except Exception:
                    pass
            sent = False
            if img_u.startswith("http") and len(cap) <= 1020:
                try:
                    await bot.send_photo(chat_id=chat_id, photo=img_u, caption=cap, parse_mode=ParseMode.HTML, reply_markup=kb)
                    sent = True
                except Exception:
                    # Fallback: download photo bytes directly when Telegram rejects remote URL/CDN
                    try:
                        r_img = await _get_http_client().get(img_u, timeout=8.0)
                        if r_img.status_code == 200 and len(r_img.content) > 1000:
                            await bot.send_photo(chat_id=chat_id, photo=r_img.content, caption=cap, parse_mode=ParseMode.HTML, reply_markup=kb)
                            sent = True
                    except Exception:
                        sent = False
            if not sent:
                try:
                    await bot.send_message(chat_id=chat_id, text=cap, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=False)
                except Exception:
                    pass
            sent_count += 1
            await asyncio.sleep(0.25)

    # REAL-TIME STREAMING: As each product finishes enriching, send it immediately!
    tasks = [asyncio.create_task(_enrich_with_retry(idx, it)) for idx, it in batch]
    for fut in asyncio.as_completed(tasks):
        try:
            idx_done, it_done = await fut
            if not EXP_STOP_FLAGS.get(chat_id):
                await _deliver_card(idx_done, it_done)
        except Exception:
            pass

    if prep_msg and not prep_deleted:
        try:
            await prep_msg.delete()
        except Exception:
            pass

    elapsed_b = round(time.monotonic() - t0_batch, 1)
    stopped = bool(EXP_STOP_FLAGS.get(chat_id))
    nav_rows = []
    if not stopped and end_idx < total:
        rem = total - end_idx
        nxt_cnt = min(rem, count if count <= 10 else 20)
        nav_rows.append([styled_btn(f"⚡ Stream Next {nxt_cnt} ({rem} left)", callback_data=f"exp:show:{nxt_cnt}:{end_idx}", style="success")])
    nav_rows.append([
        styled_btn("📏 Change Size", callback_data="exp:resize", style="primary"),
        styled_btn("💰 Change Price", callback_data="exp:reprice", style="primary"),
    ])
    nav_rows.append([
        styled_btn("🔍 New Search", callback_data="exp:store:ajio", style="primary"),
        styled_btn("🏠 Home", callback_data="menu:home", style="primary"),
    ])
    skip_note = f" · {skipped_size_count} skipped (Size {html.escape(size_f)} OOS)" if (size_f and skipped_size_count > 0) else ""
    sz_badge = f" in Size {html.escape(size_f)}" if size_f else ""
    status_txt = (
        f"<b>⏹️ Stopped after {sent_count} product(s){sz_badge} · ⚡ {elapsed_b:.1f}s</b>"
        if stopped
        else f"<b>✅ Loaded {sent_count} product(s){sz_badge} (scanned {start_idx + 1}–{end_idx}/{total}{skip_note}) · ⚡ {elapsed_b:.1f}s</b>"
    )
    await bot.send_message(
        chat_id=chat_id,
        text=status_txt,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(nav_rows),
    )


# ==================== ADMIN PANEL RENDERERS (ADMIN ONLY) ====================
def _render_admin_dashboard_bundle(db) -> Tuple[str, str, InlineKeyboardMarkup]:
    today = _ist_today_str()
    users = db.query(BotUser).all()
    total_users = len(users)
    pending_users = sum(1 for u in users if u.status == "pending")
    credits_today = sum(int(u.credits_used_today or 0) for u in users if u.credits_reset_date == today)
    links_tracked = db.query(UserWatch).count()
    env_warn = ""
    env_warn_fb = ""
    if ADMIN_TELEGRAM_ID == 0:
        env_warn = "<p><b>⚠️ Tip: Set ADMIN_TELEGRAM_ID in Render Env to lock Admin permanently.</b></p>"
        env_warn_fb = "\n<b>⚠️ Set ADMIN_TELEGRAM_ID in Render Env to lock Admin permanently.</b>"

    rich = (
        "<p><b>👑 ADMIN DASHBOARD</b></p>"
        "<table>"
        "<tr><th><b>Metric</b></th><th><b>Value</b></th></tr>"
        f"<tr><td><b>👥 Users</b></td><td><b>{total_users} ({pending_users} pending)</b></td></tr>"
        f"<tr><td><b>🔗 Links Tracked</b></td><td><b>{links_tracked}</b></td></tr>"
        f"<tr><td><b>⚡ Credits Used Today</b></td><td><b>{credits_today:,}</b></td></tr>"
        "</table>"
        f"{env_warn}"
    )
    fb = (
        "<b>👑 ADMIN DASHBOARD</b>\n"
        f"<blockquote><b>"
        f"👥 Users: {total_users} ({pending_users} pending)\n"
        f"🔗 Links tracked: {links_tracked}\n"
        f"⚡ Credits used today: {credits_today:,}"
        f"</b></blockquote>{env_warn_fb}"
    )
    pend_lbl = f"⏳ Pending ({pending_users})" if pending_users > 0 else "⏳ Pending"
    kb = InlineKeyboardMarkup([
        [styled_btn("👥 Users", callback_data="adm:users", style="primary"),
         styled_btn(pend_lbl, callback_data="adm:pending", style="success" if pending_users > 0 else "primary")],
        [styled_btn("📊 Usage", callback_data="adm:usage", style="primary"),
         styled_btn("📜 Logs", callback_data="menu:logs", style="primary")],
        [styled_btn("🖥️ Render Health", callback_data="cfg:render_health", style="primary"),
         styled_btn("📡 Live Status", callback_data="menu:status", style="primary")],
        [styled_btn("⚙️ Settings", callback_data="menu:settings", style="primary"),
         styled_btn("⬅️ Back", callback_data="menu:home", style="primary")],
    ])
    return rich, fb, kb


def _render_admin_users_bundle(db, filter_status: str = "all") -> Tuple[str, str, InlineKeyboardMarkup]:
    today = _ist_today_str()
    q = db.query(BotUser)
    if filter_status == "pending":
        q = q.filter(BotUser.status == "pending")
    users = q.order_by(BotUser.created_at.desc()).limit(20).all()

    title = "⏳ PENDING REQUESTS" if filter_status == "pending" else "👥 ALL USERS"
    if not users:
        empty_msg = "No pending requests." if filter_status == "pending" else "No users registered yet."
        kb = InlineKeyboardMarkup([[styled_btn("⬅️ Back", callback_data="adm:dash", style="primary")]])
        return f"<p><b>{title}</b></p><p><b>{empty_msg}</b></p>", f"<b>{title}</b>\n<b>{empty_msg}</b>", kb

    tbl_rows = ["<tr><th><b>User</b></th><th><b>Status</b></th><th><b>Today</b></th></tr>"]
    fb_lines = []
    btns = []
    for u in users:
        dot = "🟢" if u.status == "allowed" else ("⏳" if u.status == "pending" else "⛔")
        nm = (u.full_name or u.username or str(u.chat_id))[:18]
        cr = int(u.credits_used_today or 0) if u.credits_reset_date == today else 0
        tbl_rows.append(
            f"<tr><td><b>{html.escape(nm)}</b></td><td><b>{dot} {u.status.title()}</b></td><td><b>{cr}</b></td></tr>"
        )
        fb_lines.append(f"<b>{dot} {html.escape(nm)} · {u.status.title()} · {cr} cr today</b>")
        btns.append(styled_btn(f"{dot} {nm[:16]}", callback_data=f"adm:user:{u.chat_id}", style="primary"))

    rows = [btns[i : i + 2] for i in range(0, len(btns), 2)]
    rows.append([styled_btn("⬅️ Back", callback_data="adm:dash", style="primary")])

    rich = f"<p><b>{title} ({len(users)})</b></p><table>{''.join(tbl_rows)}</table><p><b>Tap a user to manage access &amp; daily limit.</b></p>"
    fb = f"<b>{title} ({len(users)})</b>\n<blockquote>" + "\n".join(fb_lines) + "</blockquote>"
    return rich, fb, InlineKeyboardMarkup(rows)


def _render_admin_usage_bundle(db) -> Tuple[str, str, InlineKeyboardMarkup]:
    today = _ist_today_str()
    users = db.query(BotUser).order_by(BotUser.credits_used_total.desc()).limit(15).all()
    tbl_rows = ["<tr><th><b>User</b></th><th><b>Today</b></th><th><b>Total</b></th></tr>"]
    fb_lines = []
    for u in users:
        nm = (u.full_name or u.username or str(u.chat_id))[:16]
        cr_t = int(u.credits_used_today or 0) if u.credits_reset_date == today else 0
        cr_all = int(u.credits_used_total or 0)
        lim = "∞" if int(u.daily_credit_limit or 0) == 0 else str(u.daily_credit_limit)
        tbl_rows.append(f"<tr><td><b>{html.escape(nm)}</b></td><td><b>{cr_t}/{lim}</b></td><td><b>{cr_all:,}</b></td></tr>")
        fb_lines.append(f"<b>• {html.escape(nm)}: {cr_t}/{lim} today · {cr_all:,} total</b>")
    if not fb_lines:
        fb_lines.append("<b>No usage recorded yet.</b>")
    rich = "<p><b>📊 CREDIT USAGE BY USER</b></p>" + (f"<table>{''.join(tbl_rows)}</table>" if users else "<p><b>No usage recorded yet.</b></p>")
    fb = "<b>📊 CREDIT USAGE BY USER</b>\n<blockquote>" + "\n".join(fb_lines) + "</blockquote>"
    kb = InlineKeyboardMarkup([
        [styled_btn("👥 Users", callback_data="adm:users", style="primary"),
         styled_btn("⬅️ Back", callback_data="adm:dash", style="primary")],
    ])
    return rich, fb, kb


def _render_admin_user_detail_bundle(db, target_chat_id: int) -> Tuple[str, str, InlineKeyboardMarkup]:
    today = _ist_today_str()
    u = db.query(BotUser).filter(BotUser.chat_id == target_chat_id).first()
    if not u:
        return "", "<b>❌ User not found.</b>", InlineKeyboardMarkup([[styled_btn("⬅️ Back", callback_data="adm:users", style="primary")]])

    links_cnt = db.query(UserWatch).filter(UserWatch.chat_id == target_chat_id).count()
    alerts_cnt = db.query(Alert).filter(Alert.chat_id == target_chat_id, Alert.is_active == True).count()
    cr_today = int(u.credits_used_today or 0) if u.credits_reset_date == today else 0
    cr_total = int(u.credits_used_total or 0)
    lim = int(u.daily_credit_limit or 0)
    lim_str = "Unlimited" if (lim == 0 or _is_admin(target_chat_id)) else f"{lim}/day"
    st_badge = "🟢 Allowed" if u.status == "allowed" else ("⏳ Pending" if u.status == "pending" else "⛔ Blocked")
    disp_nm = html.escape(u.full_name or "User")
    disp_un = f" (@{html.escape(u.username)})" if u.username else ""

    rich = (
        f"<p><b>👤 {disp_nm}{disp_un} · {st_badge}</b></p>"
        "<table>"
        "<tr><th><b>Field</b></th><th><b>Value</b></th></tr>"
        f"<tr><td><b>User ID</b></td><td><b><code>{target_chat_id}</code></b></td></tr>"
        f"<tr><td><b>Links · Alerts</b></td><td><b>{links_cnt} · {alerts_cnt}</b></td></tr>"
        f"<tr><td><b>Credits</b></td><td><b>{cr_today} today · {cr_total:,} total</b></td></tr>"
        f"<tr><td><b>Daily Limit</b></td><td><b>{lim_str}</b></td></tr>"
        "</table>"
    )
    fb = (
        f"<b>👤 {disp_nm}{disp_un} · {st_badge}</b>\n"
        f"<blockquote><b>"
        f"ID: <code>{target_chat_id}</code>\n"
        f"Links: {links_cnt} · Alerts: {alerts_cnt}\n"
        f"Credits: {cr_today} today · {cr_total:,} total\n"
        f"Daily Limit: {lim_str}"
        f"</b></blockquote>"
    )
    rows = [
        [styled_btn("🔗 View Links", callback_data=f"adm:links:{target_chat_id}", style="primary"),
         styled_btn("📜 User Logs", callback_data=f"adm:ulogs:{target_chat_id}:all:0", style="success")],
        [styled_btn("🎯 Set Daily Limit", callback_data=f"adm:limit:{target_chat_id}", style="primary")],
    ]
    if not _is_admin(target_chat_id):
        if u.status == "allowed":
            rows.append([
                styled_btn("⛔ Block", callback_data=f"adm:block:{target_chat_id}", style="danger"),
                styled_btn("⬅️ Back", callback_data="adm:users", style="primary"),
            ])
        else:
            rows.append([
                styled_btn("✅ Allow", callback_data=f"adm:allow:{target_chat_id}", style="success"),
                styled_btn("⬅️ Back", callback_data="adm:users", style="primary"),
            ])
    else:
        rows.append([styled_btn("⬅️ Back", callback_data="adm:users", style="primary")])
    return rich, fb, InlineKeyboardMarkup(rows)


def _render_admin_user_links_bundle(db, target_chat_id: int) -> Tuple[str, str, InlineKeyboardMarkup]:
    watches = (
        db.query(UserWatch)
        .filter(UserWatch.chat_id == target_chat_id)
        .order_by(UserWatch.created_at.desc())
        .limit(15)
        .all()
    )
    if not watches:
        kb = InlineKeyboardMarkup([[styled_btn("⬅️ Back", callback_data=f"adm:user:{target_chat_id}", style="primary")]])
        return "", "<b>🔗 No tracked links for this user.</b>", kb
    tbl_rows = ["<tr><th><b>Product</b></th><th><b>Price</b></th></tr>"]
    fb_lines = []
    for w in watches:
        p = w.product
        if not p:
            continue
        pm = get_platform_meta(getattr(p, "platform", "") or detect_platform(p.url) or "ajio")
        nm = f"{pm['icon']} {p.brand} — {p.title[:26]}"
        pr = f"₹{p.final_payable:,}"
        tbl_rows.append(f"<tr><td><b>{html.escape(nm)}</b></td><td><b>{pr}</b></td></tr>")
        fb_lines.append(f"<b>• {html.escape(nm)} · {pr}</b>")
    rich = f"<p><b>🔗 USER LINKS ({len(watches)})</b></p><table>{''.join(tbl_rows)}</table>"
    fb = f"<b>🔗 USER LINKS ({len(watches)})</b>\n<blockquote>" + "\n".join(fb_lines) + "</blockquote>"
    kb = InlineKeyboardMarkup([[styled_btn("⬅️ Back", callback_data=f"adm:user:{target_chat_id}", style="primary")]])
    return rich, fb, kb


def _render_admin_user_logs_bundle(
    db,
    target_chat_id: int,
    filter_mode: str = "all",
    page: int = 0,
) -> Tuple[str, str, InlineKeyboardMarkup]:
    """Per-user activity logs viewer for Admin using the clean bold Unicode box layout."""
    per_page = 8
    page = max(0, int(page or 0))
    fm = (filter_mode or "all").strip().lower()
    if fm not in ("all", "check", "alert", "error"):
        fm = "all"

    u = db.query(BotUser).filter(BotUser.chat_id == target_chat_id).first()
    disp_nm = html.escape((u.full_name if u and u.full_name else f"User {target_chat_id}"))
    disp_un = f" (@{html.escape(u.username)})" if (u and u.username) else ""
    today = _ist_today_str()
    cr_today = int(u.credits_used_today or 0) if (u and u.credits_reset_date == today) else 0
    cr_total = int(u.credits_used_total or 0) if u else 0
    lim = int(u.daily_credit_limit or 0) if u else 0
    lim_str = "Unlimited" if (lim == 0 or _is_admin(target_chat_id)) else f"{lim}/day"

    watch_rows = db.query(UserWatch).filter(UserWatch.chat_id == target_chat_id).all()
    alert_rows = db.query(Alert).filter(Alert.chat_id == target_chat_id).all()
    user_urls = set()
    for w in watch_rows:
        if w.product and w.product.url:
            user_urls.add(w.product.url.strip())
    for a in alert_rows:
        if a.product and a.product.url:
            user_urls.add(a.product.url.strip())

    active_alerts_cnt = sum(1 for a in alert_rows if a.is_active)

    all_db_logs = db.query(ActivityLog).order_by(ActivityLog.id.desc()).limit(1500).all()
    user_logs = []
    for r in all_db_logs:
        r_cid = getattr(r, "chat_id", None)
        if r_cid == target_chat_id:
            user_logs.append(r)
        elif r_cid is None and r.site_url and r.site_url.strip() in user_urls:
            user_logs.append(r)

    ok_cnt = sum(1 for r in user_logs if r.status in ("OK", "OOS", "INFO"))
    alert_cnt = sum(1 for r in user_logs if r.event_type in ("ALERT_HIT", "ALERT_SAVE") or r.status == "ALERT")
    err_cnt = sum(1 for r in user_logs if r.status in ("ERR", "ERROR", "FAIL") or r.event_type == "ERROR")
    tot_logs = len(user_logs)

    if fm == "check":
        filtered = [r for r in user_logs if r.event_type in ("TRACK", "AUTO_CHECK", "CHECK_ALL", "REFRESH", "COLOR_SWITCH", "EXP_SEARCH", "EXP_TRACK")]
        mode_tag = "CHECKS"
    elif fm == "alert":
        filtered = [r for r in user_logs if r.event_type in ("ALERT_HIT", "ALERT_SAVE", "ALERT_BULK") or r.status == "ALERT"]
        mode_tag = "ALERTS"
    elif fm == "error":
        filtered = [r for r in user_logs if r.status in ("ERR", "ERROR", "FAIL") or r.event_type == "ERROR"]
        mode_tag = "ERRORS"
    else:
        filtered = user_logs
        mode_tag = ""

    total_pages = max(1, (len(filtered) + per_page - 1) // per_page)
    if page >= total_pages:
        page = total_pages - 1
    chunk = filtered[page * per_page : (page + 1) * per_page]

    entry_cards = [_format_box_log_entry(r, show_user=False) for r in chunk]

    credits_box = (
        f"┏━ 💳 {_sans_bold('CREDITS')}\n"
        f"┃ Today  ▸ -{cr_today:,} cr\n"
        f"┃ Total  ▸ -{cr_total:,} cr\n"
        f"┃ Limit  ▸ {lim_str}\n"
        f"┗━━━━━━━━━━━━━━"
    )
    stats_box = (
        f"┏━ 📊 {_sans_bold('STATS')} ▸ {tot_logs:,}\n"
        f"┃ 🟢 {ok_cnt} · 🔔 {alert_cnt} · 🔴 {err_cnt}\n"
        f"┃ 📦 Links ▸ {len(watch_rows)} · 🔔 Alerts ▸ {active_alerts_cnt}\n"
        f"┗━━━━━━━━━━━━━━"
    )
    _ref_hm = datetime.now(IST).strftime("%I:%M %p").lstrip("0")
    _title_txt = _sans_bold(f"USER LOGS · {mode_tag}" if mode_tag else "USER LOGS")
    header_part = (
        f"{_title_txt} ✦ {page + 1}/{total_pages}\n"
        f"👤 {disp_nm}{disp_un}\n"
        f"🕑 Updated {_ref_hm}\n\n"
        f"{credits_box}\n\n"
        f"{stats_box}\n\n\n"
    )
    footer_part = (
        f"\n\n━━━━━━━━━━━━━━\n"
        f"📄 Page {page + 1}/{total_pages}" + (" · ⏭️ Next" if page + 1 < total_pages else " · ✅ End")
    )

    if entry_cards:
        shown = list(entry_cards)
        body = "\n\n".join(shown)
        while len(f"<b>{header_part}{body}{footer_part}</b>") > 3950 and len(shown) > 1:
            shown.pop()
            body = "\n\n".join(shown)
    else:
        body = f"┏━ 📭 {_sans_bold('NO USER LOGS YET')}\n┃ No activity recorded for this user\n┗━━━━━━━━━━━━━━"

    fb = f"<b>{header_part}{body}{footer_part}</b>"

    row_filters = [
        styled_btn(("✓ All" if fm == "all" else "All"), callback_data=f"adm:ulogs:{target_chat_id}:all:0", style=("success" if fm == "all" else "primary")),
        styled_btn(("✓ Checks" if fm == "check" else "Checks"), callback_data=f"adm:ulogs:{target_chat_id}:check:0", style=("success" if fm == "check" else "primary")),
        styled_btn(("✓ Alerts" if fm == "alert" else "Alerts"), callback_data=f"adm:ulogs:{target_chat_id}:alert:0", style=("success" if fm == "alert" else "primary")),
        styled_btn(("✓ Errors" if fm == "error" else "Errors"), callback_data=f"adm:ulogs:{target_chat_id}:error:0", style=("success" if fm == "error" else "primary")),
    ]
    nav_row = []
    if page > 0:
        nav_row.append(styled_btn("◀ Prev", callback_data=f"adm:ulogs:{target_chat_id}:{fm}:{page - 1}", style="primary"))
    nav_row.append(styled_btn(f"{page + 1} / {total_pages}", callback_data=f"adm:ulogs:{target_chat_id}:{fm}:{page}", style="primary"))
    if page + 1 < total_pages:
        nav_row.append(styled_btn("Next ▶", callback_data=f"adm:ulogs:{target_chat_id}:{fm}:{page + 1}", style="primary"))

    kb = InlineKeyboardMarkup([
        row_filters,
        nav_row,
        [styled_btn("🔄 Refresh", callback_data=f"adm:ulogs:{target_chat_id}:{fm}:{page}", style="success"),
         styled_btn("⬅️ Back to User", callback_data=f"adm:user:{target_chat_id}", style="primary")],
        [styled_btn("👥 All Users", callback_data="adm:users", style="primary"),
         styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
    ])
    return "", fb, kb


def settings_menu_rich_bundle(chat_id: int = 0) -> Tuple[str, str, InlineKeyboardMarkup]:
    db = SessionLocal()
    try:
        sapi_keys = _get_scraperapi_keys(db)
        px_list = _get_proxies(db)
        d_fee, free_min, p_fee = _get_fee_config(db)
        interval = _get_interval_minutes(db)
        qh_on = _is_quiet_hours_enabled(db)
        qh_now = _is_in_ist_quiet_hours(db)
        aff_on = get_setting_str(db, "aff_enabled", "0") == "1"
        loot_on = get_setting_str(db, "loot_enabled", "0") == "1"
        loot_ch = get_setting_str(db, "loot_channel_id", "")
        loot_md = get_setting_int(db, "loot_min_discount", 60)
        wv_on = webapp_app.is_webview_on(db, chat_id or ADMIN_TELEGRAM_ID or 0)
        ai_on = bool(_get_gemini_api_key(db))
    finally:
        db.close()

    pool = load_cookie_pool()
    profs = pool.get("profiles") or []
    active_idx = pool.get("active", 0)
    active_ck = profs[active_idx]["name"] if (profs and 0 <= active_idx < len(profs)) else "None"

    sapi_val = f"🟢 {len(sapi_keys)} / {MAX_API_KEYS} Keys (Auto-Rotate)" if sapi_keys else f"🔴 0 / {MAX_API_KEYS} Keys"
    px_val = f"🟢 {len(px_list)} / {MAX_PROXIES} Proxies (0-Credit First)" if px_list else f"⚪ 0 / {MAX_PROXIES} Proxies"
    ck_val = f"🟢 {len(profs)} Saved ({active_ck[:18]})" if profs else "⚪ Optional"
    qh_val = ("🌙 ON · Active Now (1–7 AM IST)" if qh_now else "🌙 ON (1–7 AM IST)") if qh_on else "☀️ OFF (24/7 Checks)"
    aff_val = "🟢 Active" if aff_on else "⚪ Off"
    loot_val = f"🟢 {loot_ch} (≥{loot_md}% / ATL)" if (loot_on and loot_ch) else "⚪ Off"

    rich = (
        "<p><b>⚙️ SETTINGS  ·  CONFIGURATION</b></p>"
        "<table>"
        "<tr><th><b>Module</b></th><th><b>Status</b></th></tr>"
        f"<tr><td><b>ScraperAPI Pool</b></td><td><b>{html.escape(sapi_val)}</b></td></tr>"
        f"<tr><td><b>Proxy Pool</b></td><td><b>{html.escape(px_val)}</b></td></tr>"
        f"<tr><td><b>Ajio Cookies</b></td><td><b>{html.escape(ck_val)}</b></td></tr>"
        f"<tr><td><b>Auto-Check Speed</b></td><td><b>Every {interval} min</b></td></tr>"
        f"<tr><td><b>Quiet Hours</b></td><td><b>{html.escape(qh_val)}</b></td></tr>"
        f"<tr><td><b>Affiliate Links</b></td><td><b>{html.escape(aff_val)}</b></td></tr>"
        f"<tr><td><b>Loot Channel</b></td><td><b>{html.escape(loot_val)}</b></td></tr>"
        f"<tr><td><b>AI &amp; Auto-QA</b></td><td><b>{html.escape('🟢 Active' if ai_on else '⚪ Tap AI & Auto-QA')}</b></td></tr>"
        "</table>"
    )
    fb = (
        "<b>⚙️ SETTINGS  ·  CONFIGURATION</b>\n"
        f"<blockquote><b>"
        f"ScraperAPI: {html.escape(sapi_val)}\n"
        f"Proxy Pool: {html.escape(px_val)}\n"
        f"Cookies: {html.escape(ck_val)}\n"
        f"Speed: Every {interval} min\n"
        f"Quiet Hours: {html.escape(qh_val)}\n"
        f"Affiliate: {html.escape(aff_val)} · Loot: {html.escape(loot_val)}"
        f"</b></blockquote>"
    )
    return rich, fb, settings_menu_keyboard(qh_on=qh_on, aff_on=aff_on, loot_on=loot_on, wv_on=wv_on)


def settings_menu_text() -> str:
    _, fb, _ = settings_menu_rich_bundle()
    return fb


SCRAPERAPI_DASHBOARD_URL = "https://dashboard.scraperapi.com"


def settings_menu_keyboard(qh_on: bool = False, aff_on: bool = False, loot_on: bool = False, wv_on: bool = True) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [styled_btn("🚀 API Keys & Credits", callback_data="cfg:api_menu", style="success"),
             styled_btn("🌐 Scraper", callback_data="cfg:scraper_web", style="success")],
            [styled_btn("🌐 Proxy Pool", callback_data="cfg:px_menu", style="primary"),
             styled_btn("🍪 Ajio Cookies", callback_data="cfg:cookie_menu", style="primary")],
            [styled_btn("⏱️ Check Speed", callback_data="menu:speed", style="primary"),
             styled_btn("🎨 Store Logos", callback_data="cfg:logos", style="primary")],
            [styled_btn("🌙 Quiet 1–7 AM: ON" if qh_on else "☀️ Quiet 1–7 AM: OFF", callback_data="cfg:quiet_toggle", style="success" if qh_on else "primary"),
             styled_btn("📱 Mini-App: ON" if wv_on else "📱 Mini-App: OFF", callback_data="cfg:wv_toggle", style="success" if wv_on else "primary")],
            [styled_btn("🤖 AI & Auto-QA", callback_data="cfg:ai_menu", style="success"),
             styled_btn("💰 Affiliate Links: ON" if aff_on else "💰 Affiliate", callback_data="cfg:aff_menu", style="success" if aff_on else "primary")],
            [styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
        ]
    )


def _render_affiliate_menu_bundle(db) -> Tuple[str, str, InlineKeyboardMarkup]:
    aff_on = get_setting_str(db, "aff_enabled", "0") == "1"
    amz = get_setting_str(db, "aff_amazon_tag", "").strip()
    fk = get_setting_str(db, "aff_flipkart_id", "").strip()
    tpl = get_setting_str(db, "aff_custom_tpl", "").strip()
    st_lbl = "🟢 ON" if aff_on else "⚪ OFF"
    tpl_disp = (tpl[:38] + "…") if len(tpl) > 38 else (tpl or "Not set")
    rich_h = (
        f"<p><b>💰 AFFILIATE LINKS · SETUP</b></p>"
        f"<table>"
        f"<tr><th><b>Setting</b></th><th><b>Value</b></th></tr>"
        f"<tr><td>Status</td><td><b>{st_lbl}</b></td></tr>"
        f"<tr><td>Amazon Tag</td><td><b>{html.escape(amz or 'Not set')}</b></td></tr>"
        f"<tr><td>Flipkart AffID</td><td><b>{html.escape(fk or 'Not set')}</b></td></tr>"
        f"<tr><td>Ajio/Myntra URL</td><td><b>{html.escape(tpl_disp)}</b></td></tr>"
        f"</table>"
        f"<p><b>Buy buttons pe automatically aapka affiliate tag lag jayega.</b></p>"
    )
    fb_h = (
        f"<b>💰 AFFILIATE LINKS · SETUP</b>\n\n"
        f"<blockquote>"
        f"<b>Status:</b> {st_lbl}\n"
        f"<b>Amazon Tag:</b> <code>{html.escape(amz or 'Not set')}</code>\n"
        f"<b>Flipkart AffID:</b> <code>{html.escape(fk or 'Not set')}</code>\n"
        f"<b>Ajio/Myntra Template:</b> <code>{html.escape(tpl_disp)}</code>"
        f"</blockquote>\n"
        f"<b>Buy buttons pe automatically aapka affiliate tag lag jayega.</b>"
    )
    kb = InlineKeyboardMarkup([
        [styled_btn("🟢 Affiliate: ON (Tap to Disable)" if aff_on else "⚪ Affiliate: OFF (Tap to Enable)", callback_data="cfg:aff_toggle", style="success" if aff_on else "primary")],
        [styled_btn("🛒 Set Amazon Tag", callback_data="cfg:aff_set_amz", style="primary"),
         styled_btn("🛍️ Set Flipkart ID", callback_data="cfg:aff_set_fk", style="primary")],
        [styled_btn("🔗 Set Ajio / Myntra Template", callback_data="cfg:aff_set_tpl", style="primary")],
        [styled_btn("🗑️ Clear All IDs", callback_data="cfg:aff_clear", style="danger"),
         styled_btn("← Back", callback_data="menu:settings", style="primary")],
    ])
    return rich_h, fb_h, kb


def _get_webview_url(db) -> str:
    u = get_setting_str(db, "scraper_webview_url", "").strip()
    return u if u.startswith("https://") else SCRAPERAPI_DASHBOARD_URL


def _set_webview_url(db, url: str) -> str:
    u = (url or "").strip()
    if not u.startswith("https://"):
        u = SCRAPERAPI_DASHBOARD_URL
    set_setting(db, "scraper_webview_url", u)
    return u


def _get_webview_bookmarks(db) -> List[Dict[str, str]]:
    raw = get_setting_str(db, "scraper_webview_bookmarks_json", "")
    if raw:
        try:
            arr = json.loads(raw)
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict) and str(x.get("url", "")).startswith("https://")][:6]
        except Exception:
            pass
    return []


def _add_webview_bookmark(db, label: str, url: str) -> None:
    u = (url or "").strip()
    if not u.startswith("https://"):
        return
    bms = _get_webview_bookmarks(db)
    bms = [b for b in bms if b.get("url") != u]
    clean_lbl = re.sub(r"\s+", " ", (label or "").strip())[:18]
    if not clean_lbl:
        host = re.sub(r"^https?://(?:www\.)?", "", u).split("/")[0]
        clean_lbl = host[:18] or "Link"
    bms.insert(0, {"label": clean_lbl, "url": u})
    set_setting(db, "scraper_webview_bookmarks_json", json.dumps(bms[:6]))


def _render_scraper_webview_bundle(db) -> Tuple[str, str, InlineKeyboardMarkup]:
    active_u = _get_webview_url(db)
    bms = _get_webview_bookmarks(db)
    short_u = active_u if len(active_u) <= 46 else active_u[:43] + "…"
    is_def = (active_u.rstrip("/") == SCRAPERAPI_DASHBOARD_URL.rstrip("/"))
    open_lbl = "🌐 Open ScraperAPI Dashboard" if is_def else "🌐 Open Saved WebView"

    rich = (
        "<p><b>🌐 SCRAPER WEBVIEW HUB</b></p>"
        "<table>"
        "<tr><th><b>Active Link</b></th></tr>"
        f"<tr><td><b><code>{html.escape(short_u)}</code></b></td></tr>"
        "</table>"
        "<p><b>Tap Open WebView, tap 🔗 Link to change default URL, or paste any https:// link here to open instantly.</b></p>"
    )
    fb = (
        "<b>🌐 SCRAPER WEBVIEW HUB</b>\n"
        f"<b>🔗 Active: <code>{html.escape(short_u)}</code></b>\n\n"
        "<b>Tap Open WebView, tap 🔗 Link to change URL, or paste any <code>https://</code> link here to open instantly.</b>"
    )
    rows = [
        [styled_btn(open_lbl, web_app_url=active_u, style="success")],
        [styled_btn("＋ Add API Key(s)", callback_data="cfg:api_add", style="primary"),
         styled_btn("🔗 Link", callback_data="cfg:wv_link", style="primary")],
    ]
    # Extra saved quick-open WebView shortcuts (excluding the active URL so there's no duplicate)
    extra_bms = [b for b in bms if b.get("url") != active_u][:4]
    if not is_def and all(b.get("url", "").rstrip("/") != SCRAPERAPI_DASHBOARD_URL.rstrip("/") for b in extra_bms):
        extra_bms.append({"label": "ScraperAPI", "url": SCRAPERAPI_DASHBOARD_URL})
    for i in range(0, len(extra_bms), 2):
        pair = [
            styled_btn(f"⚡ {b['label']}", web_app_url=b["url"], style="primary")
            for b in extra_bms[i : i + 2]
        ]
        rows.append(pair)
    rows.append([
        styled_btn("← Settings", callback_data="menu:settings", style="primary"),
        styled_btn("🏠 Home", callback_data="menu:home", style="primary"),
    ])
    return rich, fb, InlineKeyboardMarkup(rows)


def _render_wv_link_editor_bundle(db) -> Tuple[str, str, InlineKeyboardMarkup]:
    active_u = _get_webview_url(db)
    bms = _get_webview_bookmarks(db)
    rich = (
        "<p><b>🔗 SET WEBVIEW LINK</b></p>"
        "<table>"
        "<tr><th><b>Current Saved Link</b></th></tr>"
        f"<tr><td><b><code>{html.escape(active_u[:52])}</code></b></td></tr>"
        "</table>"
        "<p><b>Send any https:// URL to set &amp; open it in WebView (or Name | https://... to save a named shortcut).</b></p>"
    )
    fb = (
        "<b>🔗 SET WEBVIEW LINK</b>\n"
        f"<b>Current: <code>{html.escape(active_u[:52])}</code></b>\n\n"
        "<b>Send any <code>https://</code> URL to set &amp; open it in WebView (or <code>Name | https://...</code>).</b>"
    )
    rows = [
        [styled_btn("🔄 Default (ScraperAPI)", callback_data="cfg:wv_reset", style="primary")],
    ]
    if bms:
        rows[0].append(styled_btn("🗑️ Clear Saved Links", callback_data="cfg:wv_clr_bm", style="danger"))
    rows.append([
        styled_btn("← Back", callback_data="cfg:scraper_web", style="primary"),
        styled_btn("✕ Cancel", callback_data="cfg:cancel", style="danger"),
    ])
    return rich, fb, InlineKeyboardMarkup(rows)


async def _render_api_manager_bundle(db) -> Tuple[str, str, InlineKeyboardMarkup]:
    keys = _get_scraperapi_keys(db)
    rows = [
        [styled_btn("＋ Add API Key(s)", callback_data="cfg:api_add", style="success"),
         styled_btn("🔄 Refresh", callback_data="cfg:api_menu", style="primary")],
    ]
    if not keys:
        rich = (
            f"<p><b>🚀 SCRAPERAPI KEY POOL  ·  0 / {MAX_API_KEYS}</b></p>"
            "<p><b>No API keys added yet. Tap ＋ Add API Key(s) below to add 1 or more keys.</b></p>"
        )
        fb = (
            f"<b>🚀 SCRAPERAPI KEY POOL  ·  0 / {MAX_API_KEYS}</b>\n"
            "<blockquote><b>No API keys added yet. Tap ＋ Add API Key(s) below.</b></blockquote>"
        )
    else:
        meta = _sync_key_meta_timestamps(db, keys)
        details = await check_all_scraperapi_credits(keys)
        total_rem = sum(d["remaining"] for d in details if d["ok"])
        total_lim = sum(d["limit"] for d in details if d["ok"])
        bar = _progress_bar(total_rem, total_lim, width=10)
        t_rows = ["<tr><th><b>#</b></th><th><b>API Key</b></th><th><b>Credits</b></th><th><b>Validity</b></th></tr>"]
        fb_lines = []
        del_btns = []
        now_ts = int(time.time())
        ist_tz = timezone(timedelta(hours=5, minutes=30))
        for idx, d in enumerate(details):
            ok_active = bool(d["ok"] and d["remaining"] > 0)
            rem_s = f"{d['remaining']:,} / {d['limit']:,}" if d["ok"] else "Error"
            m_rec = meta.get(d["masked"]) or {}
            added_at = int(m_rec.get("added_at") or now_ts)
            exp_ts = added_at + (7 * 86400)
            exp_dt_str = datetime.fromtimestamp(exp_ts, ist_tz).strftime("%d %b")
            rem_sec = max(0, exp_ts - now_ts)
            rem_d = rem_sec // 86400
            rem_h = (rem_sec % 86400) // 3600

            if not ok_active:
                val_s = "🔴 Expired"
            elif d.get("expiry_raw"):
                val_s = f"🟢 {str(d['expiry_raw'])[:10]}"
            elif int(d.get("limit") or 0) == 1000:
                val_s = "🟢 Monthly"
            elif rem_sec <= 0:
                val_s = f"⏰ Ends {exp_dt_str}"
            elif rem_sec <= 36 * 3600:
                val_s = f"⚠️ {rem_d}d {rem_h}h ({exp_dt_str})" if rem_d > 0 else f"⚠️ {max(1, rem_h)}h ({exp_dt_str})"
            else:
                val_s = f"🟢 {rem_d}d {rem_h}h ({exp_dt_str})"

            t_rows.append(
                f"<tr><td><b>{idx + 1}</b></td><td><b>{html.escape(d['masked'])}</b></td><td><b>{html.escape(rem_s)}</b></td><td><b>{html.escape(val_s)}</b></td></tr>"
            )
            fb_lines.append(f"<b>#{idx + 1} <code>{html.escape(d['masked'])}</code> — {html.escape(rem_s)} · {html.escape(val_s)}</b>")
            del_btns.append(
                styled_btn(f"🗑️ #{idx + 1}", callback_data=f"cfg:api_del:{idx}", style="danger")
            )
        for i in range(0, len(del_btns), 3):
            rows.append(del_btns[i : i + 3])
        rows.append([styled_btn("🧹 Remove Expired Keys", callback_data="cfg:api_prune_expired", style="danger")])
        rich = (
            f"<p><b>🚀 SCRAPERAPI KEY POOL  ·  {len(keys)} / {MAX_API_KEYS}</b></p>"
            f"<p><b>💳 {total_rem:,} / {total_lim:,} left  ·  {bar}</b></p>"
            f"<table>{''.join(t_rows)}</table>"
        )
        fb = (
            f"<b>🚀 SCRAPERAPI KEY POOL  ·  {len(keys)} / {MAX_API_KEYS}</b>\n"
            f"<b>💳 {total_rem:,} / {total_lim:,} left  ·  {bar}</b>\n\n"
            f"<blockquote>" + "\n".join(fb_lines) + "</blockquote>"
        )
    rows.append([
        styled_btn("← Settings", callback_data="menu:settings", style="primary"),
        styled_btn("🏠 Home", callback_data="menu:home", style="primary"),
    ])
    return rich, fb, InlineKeyboardMarkup(rows)


async def _render_api_manager(db) -> Tuple[str, InlineKeyboardMarkup]:
    _, fb, kb = await _render_api_manager_bundle(db)
    return fb, kb


def _render_proxy_manager_bundle(db, page: int = 0) -> Tuple[str, str, InlineKeyboardMarkup]:
    """Executive Proxy Pool Manager: Native Rich Table + Health Bar + Semantic Controls."""
    proxies = _get_proxies(db)
    per_page = 10
    total_pages = max(1, (len(proxies) + per_page - 1) // per_page)
    page = max(0, min(int(page or 0), total_pages - 1))

    work_cnt = sum(1 for p in proxies if LAST_PROXY_RESULTS.get(p, {}).get("ok") is True)
    dead_cnt = sum(1 for p in proxies if p in LAST_PROXY_RESULTS and not LAST_PROXY_RESULTS[p].get("ok"))
    tested_cnt = work_cnt + dead_cnt

    rows = [
        [styled_btn("＋ Add Proxies", callback_data="cfg:px_add", style="success"),
         styled_btn("🧪 Test All Live", callback_data="cfg:px_test", style="primary")],
    ]

    if not proxies:
        fb = (
            f"<b>🌐 PROXY POOL  ·  0 / {MAX_PROXIES}</b>\n"
            "<blockquote><b>No proxies added yet.\nTap ＋ Add Proxies and paste <code>ip:port:user:pass</code> or <code>http://user:pass@ip:port</code> (up to 100 proxies).</b></blockquote>"
        )
        rich = (
            f"<p><b>🌐 PROXY POOL  ·  0 / {MAX_PROXIES}</b></p>"
            "<p><b>No proxies added yet. Tap ＋ Add Proxies to enable 0-credit scraping.</b></p>"
        )
    else:
        chunk = proxies[page * per_page : (page + 1) * per_page]
        start_i = page * per_page
        t_rows = ["<tr><th><b>#</b></th><th><b>Proxy Endpoint</b></th><th><b>Status</b></th></tr>"]
        fb_lines = []
        del_btns = []
        for offset, px in enumerate(chunk):
            idx = start_i + offset
            lbl = mask_proxy_label(px)
            res = LAST_PROXY_RESULTS.get(px)
            if res is None:
                st = "⚪ Untested"
            elif res.get("ok"):
                st = f"🟢 {res.get('status', 'Working')}"
            else:
                st = f"🔴 {res.get('status', 'Failed')}"
            t_rows.append(
                f"<tr><td><b>{idx + 1}</b></td><td><b>{html.escape(lbl)}</b></td><td><b>{html.escape(st)}</b></td></tr>"
            )
            fb_lines.append(f"<b>#{idx + 1} <code>{html.escape(lbl)}</code> — {html.escape(st)}</b>")
            del_btns.append(styled_btn(f"🗑️ #{idx + 1}", callback_data=f"cfg:px_del:{idx}", style="danger"))

        for i in range(0, len(del_btns), 5):
            rows.append(del_btns[i : i + 5])

        if total_pages > 1:
            nav = []
            if page > 0:
                nav.append(styled_btn("◀ Prev", callback_data=f"cfg:px_pg:{page - 1}", style="primary"))
            nav.append(styled_btn(f"{page + 1} / {total_pages}", callback_data="logs:noop", style="primary"))
            if page + 1 < total_pages:
                nav.append(styled_btn("Next ▶", callback_data=f"cfg:px_pg:{page + 1}", style="primary"))
            rows.append(nav)

        ctrl_row = []
        if dead_cnt > 0:
            ctrl_row.append(styled_btn(f"🧹 Remove Dead ({dead_cnt})", callback_data="cfg:px_prune", style="danger"))
        ctrl_row.append(styled_btn("🧹 Clear All", callback_data="cfg:px_clear", style="danger"))
        rows.append(ctrl_row)

        health = f"  ·  {_progress_bar(work_cnt, tested_cnt, 8)}" if tested_cnt > 0 else ""
        summary = f"🟢 {work_cnt} Working  ·  🔴 {dead_cnt} Dead  ·  Total {len(proxies)}{health}"
        rich = (
            f"<p><b>🌐 PROXY POOL  ·  {len(proxies)} / {MAX_PROXIES}</b></p>"
            f"<p><b>{summary}</b></p>"
            f"<table>{''.join(t_rows)}</table>"
        )
        fb = (
            f"<b>🌐 PROXY POOL  ·  {len(proxies)} / {MAX_PROXIES}</b>\n"
            f"<b>{summary}</b>\n\n"
            f"<blockquote>" + "\n".join(fb_lines) + "</blockquote>"
        )

    rows.append([
        styled_btn("← Settings", callback_data="menu:settings", style="primary"),
        styled_btn("🏠 Home", callback_data="menu:home", style="primary"),
    ])
    return rich, fb, InlineKeyboardMarkup(rows)


def _render_cookie_manager() -> Tuple[str, InlineKeyboardMarkup]:
    pool = load_cookie_pool()
    profs = pool.get("profiles") or []
    active_idx = pool.get("active", 0)
    rows = [
        [styled_btn("＋ Add Cookies (.json)", callback_data="cfg:cookie_add", style="success")],
    ]
    if not profs:
        text = (
            "<b>🍪 AJIO COOKIES  ·  0 ACCOUNTS</b>\n"
            "<blockquote><b>Optional. Tap ＋ Add Cookies or send any Ajio <code>.json</code> cookie file directly in chat.</b></blockquote>"
        )
    else:
        lines = []
        for idx, prof in enumerate(profs):
            is_act = (idx == active_idx)
            badge = "🟢 Active" if is_act else "⚪ Saved"
            name = str(prof.get("name") or f"Account #{idx + 1}")
            cnt = len(prof.get("cookies") or [])
            lines.append(f"<b>#{idx + 1} <code>{html.escape(name)}</code> ({cnt} cookies) — {badge}</b>")
            rows.append([
                styled_btn(
                    f"{'✓ Active' if is_act else 'Use'} #{idx + 1}",
                    callback_data=f"cfg:ck_use:{idx}",
                    style="success" if is_act else "primary",
                ),
                styled_btn(f"🗑️ #{idx + 1}", callback_data=f"cfg:ck_del:{idx}", style="danger"),
            ])
        rows.append([styled_btn("🧹 Clear All Cookies", callback_data="cfg:ck_clear", style="danger")])
        text = (
            f"<b>🍪 AJIO COOKIES  ·  {len(profs)} ACCOUNT(S)</b>\n\n"
            f"<blockquote>" + "\n".join(lines) + "</blockquote>\n"
            "<b>Send a .json file in chat anytime to save permanently in DB.</b>"
        )
    rows.append([
        styled_btn("← Settings", callback_data="menu:settings", style="primary"),
        styled_btn("🏠 Home", callback_data="menu:home", style="primary"),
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
            st = "⛔ Sold Out" if is_product_out_of_stock(sizes) else f"🟢 ₹{p.final_payable:,}"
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
    body = "\n".join(prod_lines) if prod_lines else "<b>No products tracked yet.</b>"
    err_note = f"\n<b>⚠️ Last Error: {html.escape(str(MONITOR_STATS['last_error'])[:100])}</b>" if MONITOR_STATS.get("last_error") else ""

    text = (
        "<b>📡 LIVE MONITOR STATUS</b>\n"
        f"<blockquote><b>"
        f"🟢 Uptime: {uptime}  ·  Last Check: {last_run}\n"
        f"OK: {ok_cnt}  ·  Errors: {err_cnt}  ·  Active Alerts: {active_alerts}"
        f"</b></blockquote>\n"
        f"<blockquote>{body}</blockquote>"
        f"{err_note}"
    )
    kb = InlineKeyboardMarkup(
        [
            [styled_btn("⚡ Check All Live", callback_data="menu:checknow", style="success"),
             styled_btn("🔄 Refresh", callback_data="menu:status", style="primary")],
            [styled_btn("📜 Bot Logs", callback_data="menu:logs", style="success"),
             styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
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



_SANS_BOLD_TRANS = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789",
    "𝗔𝗕𝗖𝗗𝗘𝗙𝗚𝗛𝗜𝗝𝗞𝗟𝗠𝗡𝗢𝗣𝗤𝗥𝗦𝗧𝗨𝗩𝗪𝗫𝗬𝗭𝗮𝗯𝗰𝗱𝗲𝗳𝗴𝗵𝗶𝗷𝗸𝗹𝗺𝗻𝗼𝗽𝗾𝗿𝘀𝘁𝘂𝘃𝘄𝘅𝘆𝘇𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵",
)


def _sans_bold(txt: str) -> str:
    return (txt or "").translate(_SANS_BOLD_TRANS)


def _fmt_ist_short_hm(dt: Optional[datetime]) -> str:
    if not dt:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST).strftime("%I:%M %p").lstrip("0")


def _short_log_product(title: str, max_len: int = 28) -> str:
    t = (title or "").strip()
    if not t:
        return ""
    if "—" in t:
        brand, rest = [x.strip() for x in t.split("—", 1)]
        rest_clean = re.sub(r"\b(Men|Women|Unisex|Regular Fit|Active Lifestyle|Training|Running)\b", "", rest, flags=re.I)
        rest_clean = re.sub(r"\s+", " ", rest_clean).strip(" -·,")
        if not rest_clean:
            rest_clean = rest
        comb = f"{brand} {rest_clean}".strip() if brand.lower() not in rest_clean.lower() else rest_clean
    else:
        comb = re.sub(r"\s+", " ", t).strip()
    if len(comb) > max_len:
        comb = comb[: max_len - 1].rstrip() + "…"
    return comb


def _format_box_log_entry(r, u_map: Optional[Dict[int, str]] = None, show_user: bool = False) -> str:
    """Formats a single ActivityLog entry as a crisp bold Unicode box card."""
    et = (r.event_type or "").upper()
    st = (r.status or "INFO").upper()
    det = (r.details or "").strip()
    det_lo = det.lower()
    cr_n = int(r.credits_used or 0)
    ts_s = _fmt_ist_short_hm(r.created_at)

    # Actor icon: 🤖 for bot/auto/alert-hit vs 👤 for user-triggered actions
    is_user_act = et in ("TRACK", "REFRESH", "COLOR_SWITCH", "ALERT_SAVE", "ALERT_BULK", "EXP_SEARCH", "EXP_TRACK", "SETTINGS", "CIRCUIT_RESET")
    actor_ic = "👤" if is_user_act else "🤖"

    plat_code = detect_platform(r.site_url or "")
    plat_ic = get_platform_meta(plat_code)["icon"] if plat_code else "🛍️"
    short_p = _short_log_product(r.product_title or "")

    # Extract structured fields from details string
    m_live = re.search(r"(?:Live|Now)\s*₹([\d,]+)", det, re.I)
    m_pay = re.search(r"(?:Payable|Bill|Final)\s*₹([\d,]+)", det, re.I)
    m_tgt = re.search(r"Target\s*(Any|₹[\d,]+)", det, re.I)
    m_spd = re.search(r"\((\d+(?:\.\d+)?)s\)", det)
    m_sz = re.search(r"Size\s+([A-Za-z0-9, /+-]+?)(?:\s*(?:·|\||Out of Stock|$))", det, re.I)
    m_in = re.search(r"In Stock:\s*([^)]+)\)", det, re.I)
    m_ev = re.search(r"Every\s+(\d+)\s*m", det, re.I)
    m_aid = re.search(r"alert\s*#(\d+)", det, re.I)

    rows: List[str] = []
    if short_p:
        rows.append(f"┃ {plat_ic} {html.escape(short_p)}")

    # Classify card title & structured key-value lines
    if et == "ALERT_HIT" or (st == "ALERT" and "alert sent" in det_lo):
        hdr = f"🔔 {_sans_bold('ALERT SENT')}"
        if m_live:
            rows.append(f"┃ 💰 Live    ▸ ₹{m_live.group(1)}")
        if m_pay:
            rows.append(f"┃ 🧾 Payable ▸ ₹{m_pay.group(1)}")
        if m_sz:
            rows.append(f"┃ 📏 Size    ▸ {html.escape(m_sz.group(1).strip()[:20])}")
    elif st == "ERR" or et == "ERROR":
        hdr = f"🔴 {_sans_bold('ERROR')}"
        clean_err = det.split("|")[-1].strip()[:64] or "Failed"
        rows.append(f"┃ 📌 Reason ▸ {html.escape(clean_err)}")
        rows.append(f"┃ 💸 Cost   ▸ {cr_n} cr")
    elif et == "ALERT_SAVE":
        if "resumed" in det_lo:
            hdr = f"▶️ {_sans_bold('ALERT RESUMED')}"
            if m_aid:
                rows.append(f"┃ 🔖 Alert   ▸ #{m_aid.group(1)}")
            elif m_ev:
                rows.append(f"┃ ⏱️ Every   ▸ {m_ev.group(1)} min")
            rows.append(f"┃ 💸 Cost    ▸ {cr_n} cr")
        elif "paused" in det_lo:
            hdr = f"⏸️ {_sans_bold('ALERT PAUSED')}"
            if m_aid:
                rows.append(f"┃ 🔖 Alert   ▸ #{m_aid.group(1)}")
            rows.append(f"┃ 💸 Cost    ▸ {cr_n} cr")
        elif "snoozed" in det_lo:
            hdr = f"🔕 {_sans_bold('ALERT SNOOZED')}"
            if m_aid:
                rows.append(f"┃ 🔖 Alert   ▸ #{m_aid.group(1)}")
            m_unt = re.search(r"until\s+([^)]+)\)", det, re.I)
            if m_unt:
                rows.append(f"┃ ⏰ Until   ▸ {html.escape(m_unt.group(1).strip())}")
        else:
            hdr = f"⏰ {_sans_bold('ALERT SET')}"
            if m_sz:
                rows.append(f"┃ 📏 Size    ▸ {html.escape(m_sz.group(1).strip()[:20])}")
            if m_tgt:
                rows.append(f"┃ 🎯 Target  ▸ {html.escape(m_tgt.group(1).strip())}")
            if m_ev:
                rows.append(f"┃ ⏱️ Every   ▸ {m_ev.group(1)} min")
    elif st == "OOS" or "sold out" in det_lo or "completely out of stock" in det_lo:
        hdr = f"⛔ {_sans_bold('SOLD OUT')}"
        if m_sz:
            rows.append(f"┃ 📏 Size   ▸ {html.escape(m_sz.group(1).strip()[:20])}")
        rows.append(f"┃ 💸 Cost   ▸ {cr_n} cr")
        if m_spd:
            rows.append(f"┃ ⏱️ Speed  ▸ {m_spd.group(1)}s")
    elif "out of stock" in det_lo and m_sz:
        hdr = f"🟡 {_sans_bold('SIZE MISSING')}"
        rows.append(f"┃ 📏 Want   ▸ {html.escape(m_sz.group(1).strip()[:20])}")
        if m_in:
            rows.append(f"┃ ✅ In     ▸ {html.escape(m_in.group(1).strip()[:24])}")
        rows.append(f"┃ 💸 Cost   ▸ {cr_n} cr")
    elif ("price" in det_lo and ">" in det and m_tgt) or ("target" in det_lo and "no alert" in det_lo and m_tgt):
        hdr = f"💰 {_sans_bold('PRICE HIGH')}"
        if m_live:
            rows.append(f"┃ 💰 Live    ▸ ₹{m_live.group(1)}")
        rows.append(f"┃ 🎯 Target  ▸ {html.escape(m_tgt.group(1).strip())}")
        rows.append(f"┃ 💸 Cost    ▸ {cr_n} cr")
    elif "cooldown" in det_lo:
        hdr = f"⏳ {_sans_bold('COOLDOWN')}"
        if m_live:
            rows.append(f"┃ 💰 Live   ▸ ₹{m_live.group(1)}")
        m_cd = re.search(r"Cooldown\s*\(([^)]+)\)", det, re.I)
        if m_cd:
            rows.append(f"┃ ⏱️ Status ▸ {html.escape(m_cd.group(1).strip()[:28])}")
        rows.append(f"┃ 💸 Cost   ▸ {cr_n} cr")
    else:
        ev_map = {
            "TRACK": ("🟢", "TRACKED"),
            "REFRESH": ("🔄", "REFRESHED"),
            "AUTO_CHECK": ("🟢", "CHECK OK"),
            "CHECK_ALL": ("⚡", "CHECK ALL"),
            "COLOR_SWITCH": ("🎨", "COLOUR SWITCH"),
            "EXP_SEARCH": ("🔍", "AJIO SEARCH"),
            "EXP_TRACK": ("📌", "SEARCH TRACK"),
            "ALERT_BULK": ("🔔", "ALERTS BULK"),
            "CIRCUIT_RESET": ("🔄", "LINK RESET"),
            "CIRCUIT_BACKOFF": ("⏳", "AUTO BACKOFF"),
            "CIRCUIT_OPEN": ("🛑", "AUTO PAUSED"),
            "SETTINGS": ("⚙️", "SETTINGS"),
            "BOOT": ("🚀", "BOT STARTED"),
            "LOOT_POST": ("📢", "LOOT POSTED"),
            "KEY_HEALTH": ("🔑", "KEY HEALTH"),
        }
        ic_e, lbl_e = ev_map.get(et, ("🔵", et or "LOG"))
        hdr = f"{ic_e} {_sans_bold(lbl_e)}"
        if m_live:
            rows.append(f"┃ 💰 Live    ▸ ₹{m_live.group(1)}")
        if m_pay:
            rows.append(f"┃ 🧾 Payable ▸ ₹{m_pay.group(1)}")
        if not m_live and not m_pay and det:
            clean_d = det.split("|")[0].strip()[:58]
            rows.append(f"┃ 📌 Note   ▸ {html.escape(clean_d)}")
        if cr_n > 0 or et in ("TRACK", "REFRESH", "AUTO_CHECK", "CHECK_ALL", "EXP_SEARCH"):
            rows.append(f"┃ 💸 Cost   ▸ {cr_n} cr")
        if m_spd:
            rows.append(f"┃ ⏱️ Speed  ▸ {m_spd.group(1)}s")

    if show_user:
        _rcid = getattr(r, "chat_id", None)
        if _rcid:
            u_lbl = (u_map or {}).get(_rcid, str(_rcid))
            rows.append(f"┃ 👤 User   ▸ {html.escape(u_lbl)}")

    return f"┏━ {actor_ic} {hdr} · {ts_s}\n" + "\n".join(rows) + "\n┗━━━━━━━━━━━━━━"

def _render_logs_viewer(filter_mode: str = "all", page: int = 0) -> Tuple[str, InlineKeyboardMarkup]:
    per_page = 8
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

        if filter_mode == "check":
            filtered = [r for r in all_rows if r.event_type in ("TRACK", "AUTO_CHECK", "CHECK_ALL", "REFRESH", "COLOR_SWITCH")]
            mode_tag = "CHECKS"
        elif filter_mode == "alert":
            filtered = [r for r in all_rows if r.event_type in ("ALERT_HIT", "ALERT_SAVE") or r.status == "ALERT"]
            mode_tag = "ALERTS"
        elif filter_mode == "error":
            filtered = [r for r in all_rows if r.status == "ERR" or r.event_type == "ERROR"]
            mode_tag = "ERRORS"
        else:
            filter_mode = "all"
            filtered = all_rows
            mode_tag = ""

        total_filtered = len(filtered)
        total_pages = max(1, (total_filtered + per_page - 1) // per_page)
        if page >= total_pages:
            page = total_pages - 1
        chunk = filtered[page * per_page : (page + 1) * per_page]

        _u_map = {}
        try:
            for _bu in db.query(BotUser).all():
                _u_map[_bu.chat_id] = f"@{_bu.username}" if _bu.username else (_bu.full_name or str(_bu.chat_id))[:16]
        except Exception:
            pass

        entry_cards = [_format_box_log_entry(r, u_map=_u_map, show_user=True) for r in chunk]
    finally:
        db.close()

    _pool_rem_sum = sum(v for v in _KEY_LAST_REMAINING.values() if isinstance(v, int) and v >= 0)
    _cr_lines = []
    if _pool_rem_sum > 0:
        _cr_lines.append(f"┃ Left   ▸ {_pool_rem_sum:,} cr")
    _cr_lines.append(f"┃ Today  ▸ -{credits_today:,} cr")
    _cr_lines.append(f"┃ Total  ▸ -{credits_total:,} cr")

    credits_box = f"┏━ 💳 {_sans_bold('CREDITS')}\n" + "\n".join(_cr_lines) + "\n┗━━━━━━━━━━━━━━"
    stats_box = (
        f"┏━ 📊 {_sans_bold('STATS')} ▸ {len(all_rows):,}\n"
        f"┃ 🟢 {ok_cnt} · 🔔 {alert_cnt} · 🔴 {err_cnt}\n"
        f"┗━━━━━━━━━━━━━━"
    )
    _ref_hm = datetime.now(IST).strftime("%I:%M %p").lstrip("0")
    _title_txt = _sans_bold(f"ACTIVITY LOGS · {mode_tag}" if mode_tag else "ACTIVITY LOGS")
    header_part = (
        f"{_title_txt} ✦ {page + 1}/{total_pages}\n"
        f"🕑 Updated {_ref_hm}\n\n"
        f"{credits_box}\n\n"
        f"{stats_box}\n\n\n"
    )
    footer_part = (
        f"\n\n━━━━━━━━━━━━━━\n"
        f"📄 Page {page + 1}/{total_pages}" + (" · ⏭️ Next" if page + 1 < total_pages else " · ✅ End")
    )

    if entry_cards:
        shown = list(entry_cards)
        body = "\n\n".join(shown)
        while len(f"<b>{header_part}{body}{footer_part}</b>") > 3950 and len(shown) > 1:
            shown.pop()
            body = "\n\n".join(shown)
    else:
        body = f"┏━ 📭 {_sans_bold('NO LOGS YET')}\n┃ Paste any link or tap Refresh All\n┗━━━━━━━━━━━━━━"

    text = f"<b>{header_part}{body}{footer_part}</b>"

    row_filters = [
        styled_btn(("✓ All" if filter_mode == "all" else "All"), callback_data="logs:all:0", style=("success" if filter_mode == "all" else "primary")),
        styled_btn(("✓ Checks" if filter_mode == "check" else "Checks"), callback_data="logs:check:0", style=("success" if filter_mode == "check" else "primary")),
        styled_btn(("✓ Alerts" if filter_mode == "alert" else "Alerts"), callback_data="logs:alert:0", style=("success" if filter_mode == "alert" else "primary")),
        styled_btn(("✓ Errors" if filter_mode == "error" else "Errors"), callback_data="logs:error:0", style=("success" if filter_mode == "error" else "primary")),
    ]

    nav_row = []
    if page > 0:
        nav_row.append(styled_btn("◀ Prev", callback_data=f"logs:{filter_mode}:{page - 1}", style="primary"))
    nav_row.append(styled_btn(f"{page + 1} / {total_pages}", callback_data="logs:noop", style="primary"))
    if page + 1 < total_pages:
        nav_row.append(styled_btn("Next ▶", callback_data=f"logs:{filter_mode}:{page + 1}", style="primary"))

    _cp_lines = [f"DMRX Logs | Today: -{credits_today}cr | Left: {_pool_rem_sum:,}cr" if _pool_rem_sum > 0 else f"DMRX Logs | Today: -{credits_today}cr"]
    for _r in chunk[:4]:
        _ts = _fmt_ist_short_hm(_r.created_at)
        _pt = (_r.product_title or _r.event_type or "Log").split("—")[0].strip()[:14]
        _cr_t = f"-{int(_r.credits_used or 0)}cr" if int(_r.credits_used or 0) > 0 else "0cr"
        _det = re.sub(r"\s+", " ", (_r.details or "")).strip()[:26]
        _cp_lines.append(f"{_ts} {_pt} ({_cr_t}): {_det}")
    _copy_payload = "\n".join(_cp_lines)[:250].strip() or "DMRX ALERT Logs: No entries yet"

    kb = InlineKeyboardMarkup(
        [
            row_filters,
            nav_row,
            [styled_btn("📊 Analyse", callback_data="logs:analyse:all", style="success"),
             styled_btn("🔄 Refresh", callback_data=f"logs:{filter_mode}:{page}", style="primary")],
            [styled_btn("📥 Download .txt", callback_data="logs_dl:menu", style="primary"),
             styled_btn("📋 Copy", copy_text=_copy_payload, style="primary")],
            [styled_btn("🗑️ Clear", callback_data="logs:clear", style="danger"),
             styled_btn("📡 Live Status", callback_data="menu:status", style="primary")],
            [styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
        ]
    )
    return text, kb


def _render_logs_analytics_bundle(db, range_key: str = "all") -> Tuple[str, str, InlineKeyboardMarkup]:
    """Accurate Bold Box Logs Analytics: exact health %, full credit accounting, real product spenders & full error reasons."""
    now = datetime.now(timezone.utc)
    now_ist = now.astimezone(IST)
    rk = (range_key or "all").strip().lower()
    if rk not in ("today", "24h", "7d", "all"):
        rk = "all"

    def _aware(dt):
        if dt is None:
            return now
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    def _exact_dur(secs: float) -> str:
        s = max(0, int(round(secs)))
        if s < 60:
            return f"{s}s"
        mins = s // 60
        hrs, rem_m = divmod(mins, 60)
        days, rem_h = divmod(hrs, 24)
        if days > 0:
            if rem_h and rem_m:
                return f"{days}d {rem_h}h {rem_m}m"
            if rem_h:
                return f"{days}d {rem_h}h"
            return f"{days}d {rem_m}m" if rem_m else f"{days}d"
        if hrs > 0:
            return f"{hrs}h {rem_m}m" if rem_m else f"{hrs}h"
        return f"{rem_m}m"

    def _trim_words(text: str, max_len: int) -> str:
        t = re.sub(r"\s+", " ", (text or "")).strip()
        if len(t) <= max_len:
            return t
        cut = t[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-(")
        return (cut if len(cut) >= max_len // 2 else t[: max_len - 1].rstrip()) + "…"

    all_rows = db.query(ActivityLog).order_by(ActivityLog.id.asc()).all()
    if rk == "today":
        cutoff = now_ist.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        range_lbl = "TODAY (IST)"
    elif rk == "24h":
        cutoff = now - timedelta(hours=24)
        range_lbl = "LAST 24 HOURS"
    elif rk == "7d":
        cutoff = now - timedelta(days=7)
        range_lbl = "LAST 7 DAYS"
    else:
        cutoff = None
        range_lbl = "ALL-TIME"

    rows = [r for r in all_rows if cutoff is None or _aware(r.created_at) >= cutoff]

    boot_rows = [r for r in all_rows if (r.event_type or "").upper() == "BOOT"]
    if boot_rows:
        uptime_sec = max(0.0, (now - _aware(boot_rows[-1].created_at)).total_seconds())
    elif all_rows:
        uptime_sec = max(0.0, (now - _aware(all_rows[0].created_at)).total_seconds())
    else:
        uptime_sec = 0.0

    if rows:
        last_dt = _aware(rows[-1].created_at)
        last_act_str = last_dt.astimezone(IST).strftime("%I:%M %p").lstrip("0")
    else:
        last_act_str = "None"

    total_ev = len(rows)
    ok_ev = 0
    err_ev = 0
    total_cr = 0
    prod_chk_cr = 0
    prod_chk_cnt = 0

    auto_cnt, auto_cr = 0, 0
    track_cnt, track_cr = 0, 0
    search_cnt, search_cr = 0, 0
    ref_cnt, ref_cr = 0, 0
    alert_hit_cnt = 0
    other_cnt, other_cr = 0, 0

    hour_counts: Dict[int, int] = {}
    plat_stats: Dict[str, List[int]] = {}  # plat -> [real_checks, credits, errors]
    prod_spend: Dict[str, List[Any]] = {}  # key -> [display_label, checks, credits]
    recent_errs: List[str] = []

    CHECK_TYPES = {"AUTO_CHECK", "CHECK_ALL", "TRACK", "EXP_TRACK", "REFRESH", "COLOR_SWITCH", "EXP_SEARCH", "ERROR"}
    PROD_CHECK_TYPES = {"AUTO_CHECK", "CHECK_ALL", "TRACK", "EXP_TRACK", "REFRESH", "COLOR_SWITCH"}

    for r in rows:
        et = (r.event_type or "").upper()
        st = (r.status or "").upper()
        cr = int(r.credits_used or 0)
        total_cr += cr
        if cr > 0 and et in PROD_CHECK_TYPES:
            prod_chk_cr += cr
            prod_chk_cnt += 1

        is_err = st in ("ERR", "ERROR", "FAIL") or et == "ERROR"
        if is_err:
            err_ev += 1
            raw_pt = (r.product_title or "").strip()
            p_code = detect_platform(r.site_url or "")
            p_name = get_platform_meta(p_code)["name"] if p_code else "Store"
            if not raw_pt:
                err_subj = f"{p_name} link"
            elif " " not in raw_pt and len(raw_pt) <= 14:
                err_subj = f"{p_name} ({raw_pt})"
            else:
                err_subj = _short_log_product(raw_pt, max_len=24)
            err_det = _trim_words(r.details or "Failed", 92)
            recent_errs.append(f"{err_subj}: {err_det}")
        else:
            ok_ev += 1

        dt_ist = _aware(r.created_at).astimezone(IST)
        hour_counts[dt_ist.hour] = hour_counts.get(dt_ist.hour, 0) + 1

        if et in ("AUTO_CHECK", "CHECK_ALL"):
            auto_cnt += 1
            auto_cr += cr
        elif et in ("TRACK", "EXP_TRACK", "COLOR_SWITCH"):
            track_cnt += 1
            track_cr += cr
        elif et == "EXP_SEARCH":
            search_cnt += 1
            search_cr += cr
        elif et == "REFRESH":
            ref_cnt += 1
            ref_cr += cr
        elif et in ("ALERT_HIT", "PRICE_DROP", "RESTOCK") or (st == "ALERT" and et != "ALERT_SAVE"):
            alert_hit_cnt += 1
        else:
            other_cnt += 1
            other_cr += cr

        # Count ONLY real checks/scrapes/errors per store (never ALERT_HIT / ALERT_SAVE!)
        u = (r.site_url or "").lower()
        if u and et in CHECK_TYPES:
            if "ajio" in u or "ajiio" in u:
                pk = "Ajio"
            elif "myntra" in u or "myntr" in u:
                pk = "Myntra"
            elif "flipkart" in u or "fkrt" in u:
                pk = "Flipkart"
            elif "amazon" in u or "amzn" in u:
                pk = "Amazon"
            else:
                pk = "Other"
            ps = plat_stats.setdefault(pk, [0, 0, 0])
            ps[0] += 1
            ps[1] += cr
            if is_err:
                ps[2] += 1

        # Group Top Spenders by REAL product (not merged by brand name!)
        if cr > 0:
            p_code = detect_platform(r.site_url or "")
            p_ic = get_platform_meta(p_code)["icon"] if p_code else "🛍️"
            raw_t = (r.product_title or "").strip()
            if et == "EXP_SEARCH":
                q_part = re.sub(r"^Ajio Search:\s*", "", raw_t, flags=re.I).strip()
                sp_key = f"SEARCH::{q_part.lower()[:30]}"
                disp_lbl = f"🔍 Ajio Search ({_trim_words(q_part, 16)})" if q_part else "🔍 Ajio Search"
            else:
                clean_u = (r.site_url or "").split("?")[0].strip().lower()
                sp_key = clean_u or raw_t.lower()[:50] or et
                short_name = _short_log_product(raw_t, max_len=24) if raw_t else f"{get_platform_meta(p_code)['name'] if p_code else 'Product'}"
                disp_lbl = f"{p_ic} {short_name}"
            sp_item = prod_spend.get(sp_key)
            if sp_item is None:
                prod_spend[sp_key] = [disp_lbl, 1, cr]
            else:
                sp_item[1] += 1
                sp_item[2] += cr

    # Exact Health % — NEVER show 100% if err_ev > 0!
    if total_ev == 0:
        ok_pct_str = "100%"
        bar_pct = 100
        health_lbl = "⚪ No Activity Yet"
    else:
        raw_ok = (ok_ev * 100.0) / total_ev
        if err_ev > 0 and raw_ok >= 99.95:
            ok_pct_str = "99.9%"
            bar_pct = 90
        elif err_ev > 0 and raw_ok >= 99.0:
            ok_pct_str = f"{raw_ok:.1f}%"
            bar_pct = 90
        else:
            ok_pct_str = f"{int(round(raw_ok))}%"
            bar_pct = int(round(raw_ok))
        if raw_ok >= 90:
            health_lbl = f"🟢 System Healthy · {ok_pct_str} OK"
        elif raw_ok >= 72:
            health_lbl = f"🟡 Minor Issues · {ok_pct_str} OK ({err_ev} err)"
        else:
            health_lbl = f"🔴 Needs Attention · {ok_pct_str} OK ({err_ev} err)"

    avg_cr = (prod_chk_cr / prod_chk_cnt) if prod_chk_cnt > 0 else 0.0

    if hour_counts:
        pk_h, pk_c = max(hour_counts.items(), key=lambda kv: kv[1])
        h12 = pk_h % 12 or 12
        ampm = "AM" if pk_h < 12 else "PM"
        peak_str = f"{h12} {ampm} ({pk_c} events)"
    else:
        peak_str = "No activity yet"

    def _box(title_txt: str, body_lines: List[str]) -> str:
        return f"┏━ {title_txt}\n" + "\n".join(f"┃ {ln}" for ln in body_lines) + "\n┗━━━━━━━━━━━━━━"

    c_overview = [
        health_lbl,
        f"{_ui_progress_bar(bar_pct, 10)}  {ok_ev:,} OK · {err_ev:,} Err",
        f"⏱️ Uptime  ▸ {_exact_dur(uptime_sec)}",
        f"🕑 Last    ▸ {last_act_str}",
        f"💳 Credits ▸ {total_cr:,} cr ({avg_cr:.1f}/chk)",
        f"🔥 Peak    ▸ {peak_str}",
    ]

    c_work = [
        f"🤖 Auto    ▸ {auto_cnt:,} ({auto_cr:,} cr)",
        f"➕ Tracks  ▸ {track_cnt:,} ({track_cr:,} cr)",
    ]
    if search_cnt > 0:
        c_work.append(f"🔍 Search  ▸ {search_cnt:,} ({search_cr:,} cr)")
    c_work.append(f"🔄 Refresh ▸ {ref_cnt:,} ({ref_cr:,} cr)")
    c_work.append(f"🔔 Alerts  ▸ {alert_hit_cnt:,}")
    if other_cnt > 0 or other_cr > 0:
        c_work.append(f"⚙️ Other   ▸ {other_cnt:,}" + (f" ({other_cr:,} cr)" if other_cr > 0 else ""))

    c_stores = []
    if plat_stats:
        total_plat_cr = sum(v[1] for v in plat_stats.values()) or 1
        total_plat_ev = sum(v[0] for v in plat_stats.values()) or 1
        active_store_cnt = len(plat_stats)
        for pk, (pc, pcr, perr) in sorted(plat_stats.items(), key=lambda kv: (kv[1][1], kv[1][0]), reverse=True)[:4]:
            raw_sh = (pcr * 100.0 / total_plat_cr) if total_cr > 0 else (pc * 100.0 / total_plat_ev)
            if raw_sh > 0 and raw_sh < 1.0:
                sh_str = "<1%"
            elif active_store_cnt > 1 and raw_sh >= 99.5:
                sh_str = "99.9%"
            else:
                sh_str = f"{int(round(raw_sh))}%"
            err_tag = f" · ⚠️ {perr} err" if perr > 0 else ""
            c_stores.append(f"{html.escape(pk)} ▸ {sh_str} · {pc:,} chk · {pcr:,} cr{err_tag}")
    else:
        c_stores.append("No store checks in this range")

    c_top = []
    if prod_spend:
        top_p = sorted(prod_spend.values(), key=lambda v: (v[2], v[1]), reverse=True)[:5]
        for idx_p, (disp_lbl, pc, pcr) in enumerate(top_p, 1):
            raw_ps = (pcr * 100.0 / total_cr) if total_cr > 0 else 0.0
            ps_str = "<1%" if (0 < raw_ps < 1.0) else f"{int(round(raw_ps))}%"
            c_top.append(f"{idx_p}. {html.escape(disp_lbl)} ▸ {pcr:,} cr ({ps_str})")
    else:
        c_top.append("0 credits spent in this period")

    cards = [
        _box(f"🩺 {_sans_bold('BOT HEALTH')}", c_overview),
        _box(f"⚡ {_sans_bold('WORK BREAKDOWN')}", c_work),
        _box(f"🏪 {_sans_bold('STORES')}", c_stores),
        _box(f"💳 {_sans_bold('TOP SPENDERS')}", c_top),
    ]
    if recent_errs:
        c_err = [f"• {html.escape(e)}" for e in recent_errs[-3:][::-1]]
        cards.append(_box(f"⚠️ {_sans_bold('RECENT ERRORS')}", c_err))

    ref_hm = now_ist.strftime("%I:%M %p").lstrip("0")
    hdr_txt = f"{_sans_bold('LOGS ANALYSE')} ✦ {_sans_bold(range_lbl)}\n🕑 Updated {ref_hm}\n\n"
    fb = "<b>" + hdr_txt + "\n\n".join(cards) + "</b>"
    while len(fb) > 3950 and len(cards) > 2:
        cards.pop()
        fb = "<b>" + hdr_txt + "\n\n".join(cards) + "</b>"

    kb = InlineKeyboardMarkup(
        [
            [
                styled_btn(("✓ Today" if rk == "today" else "Today"), callback_data="logs:analyse:today", style=("success" if rk == "today" else "primary")),
                styled_btn(("✓ 24h" if rk == "24h" else "24h"), callback_data="logs:analyse:24h", style=("success" if rk == "24h" else "primary")),
                styled_btn(("✓ 7d" if rk == "7d" else "7d"), callback_data="logs:analyse:7d", style=("success" if rk == "7d" else "primary")),
                styled_btn(("✓ All" if rk == "all" else "All"), callback_data="logs:analyse:all", style=("success" if rk == "all" else "primary")),
            ],
            [
                styled_btn("🔄 Refresh", callback_data=f"logs:analyse:{rk}", style="success"),
                styled_btn("← Back to Logs", callback_data="logs:all:0", style="primary"),
            ],
            [styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
        ]
    )
    return "", fb, kb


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


def _color_dot_emoji(color_name: str) -> str:
    """Returns a matching colour dot emoji for the product's colour name."""
    c = str(color_name or "").lower()
    if any(w in c for w in ("black", "charcoal", "ebony", "jet", "obsidian", "onyx", "carbon", "graphite", "midnight")):
        return "⚫"
    if any(w in c for w in ("white", "silver", "ivory", "cream", "pearl", "grey", "gray", "ash", "slate", "platinum", "off-white")):
        return "⚪"
    if any(w in c for w in ("blue", "navy", "indigo", "cobalt", "denim", "cyan", "teal", "aqua", "sky", "turquoise", "azure")):
        return "🔵"
    if any(w in c for w in ("red", "maroon", "burgundy", "crimson", "wine", "scarlet", "ruby", "rust", "cherry")):
        return "🔴"
    if any(w in c for w in ("green", "olive", "mint", "emerald", "lime", "sage", "forest", "khaki", "pistachio")):
        return "🟢"
    if any(w in c for w in ("yellow", "gold", "mustard", "lemon", "amber", "beige", "sand", "champagne", "tan")):
        return "🟡"
    if any(w in c for w in ("orange", "coral", "peach", "terracotta", "apricot", "tangerine")):
        return "🟠"
    if any(w in c for w in ("purple", "violet", "lavender", "lilac", "plum", "mauve", "magenta")):
        return "🟣"
    if any(w in c for w in ("brown", "chocolate", "coffee", "camel", "mocha", "walnut", "chestnut", "bronze", "copper")):
        return "🟤"
    if any(w in c for w in ("pink", "rose", "blush", "fuchsia", "salmon")):
        return "🩷"
    return "🎨"


def _clean_display_title(brand: str, title: str, max_len: int = 65) -> str:
    """Strips redundant leading brand name (e.g. 'EVOFOX — EVOFOX One S' -> 'One S') and trims cleanly."""
    t = str(title or "").strip()
    b = str(brand or "").strip()
    if b and t.lower().startswith(b.lower()):
        rest = t[len(b):].lstrip(" -–—:|,")
        if len(rest) >= 4:
            t = rest
    return t[:max_len]


def format_product_card(p: Product, db=None, selected_coupon: str = "", active_alert: Optional[Alert] = None, scrape_sec: float = 0.0) -> str:
    if not scrape_sec or scrape_sec <= 0:
        scrape_sec = _LAST_SCRAPE_SEC.get(getattr(p, "id", 0), 0.0)
    sizes = json.loads(p.sizes_json or "[]")
    coupons = json.loads(p.coupons_json or "[]")
    is_oos = is_product_out_of_stock(sizes)
    checked_ist = datetime.now(IST).strftime("%I:%M %p IST")

    eff_plat = getattr(p, "platform", "") or detect_platform(getattr(p, "url", "")) or "ajio"
    pm = get_platform_meta(eff_plat)
    title_clean = _clean_display_title(p.brand, p.title, max_len=65)
    colors = json.loads(getattr(p, "colors_json", "[]") or "[]")
    col_name = getattr(p, "color", "") or ""
    col_line = ""
    if col_name or len(colors) > 1:
        extra_c = f" · {len(colors)} Colours" if len(colors) > 1 else ""
        col_line = f"<b>🎨 {html.escape(col_name or 'Default')}{extra_c}</b>\n"

    # 1) SOLD OUT CARD (Option 3 · Full Bold 3D)
    if is_oos:
        real_oos = [str(s.get("size") or "").strip() for s in sizes[:10] if str(s.get("size") or "").strip().lower() not in ("", "one size", "free size")]
        last_p = p.current_price if p.current_price and p.current_price > 0 else p.mrp
        if p.mrp and last_p and p.mrp > last_p:
            price_line = f"<b>🏷️ Last Price: ₹{last_p:,}</b> <s>₹{p.mrp:,}</s>"
        elif last_p:
            price_line = f"<b>🏷️ Last Price: ₹{last_p:,}</b>"
        else:
            price_line = ""
        al_line = (
            f"<b>🔔 Alert Active: {_fmt_price_cond(active_alert.target_price)} · Every {active_alert.check_interval_min or 5}m</b>"
            if active_alert
            else "<b>🔔 Tap Notify Back in Stock below for instant restock alerts.</b>"
        )
        oos_body = ["<b>⛔ CURRENTLY SOLD OUT</b>"]
        if real_oos:
            oos_body.append(f"<b>⛔ Unavailable: {html.escape(' · '.join(real_oos))}</b>")
        oos_body.append("")
        oos_body.append(al_line)
        return (
            f"<b>{pm['icon']} {html.escape(p.brand.upper())} · {html.escape(pm['name'])}</b>\n"
            f"<b>{html.escape(title_clean)}</b>\n\n"
            f"{col_line}"
            f"{price_line}\n\n"
            f"<blockquote>" + "\n".join(oos_body) + f"</blockquote>\n\n"
            f"<b>⏱️ {checked_ist}{f' · ⚡ {scrape_sec:.1f}s' if scrape_sec > 0 else ''}</b>"
        )

    # 2) IN-STOCK CARD (Option 3 · Full Bold 3D + Clean 24-Char Bold Receipt)
    d_cfg, free_min, p_cfg = _plat_fees(db, getattr(p, "platform", ""), getattr(p, "url", ""))

    bill = calculate_final_bill(
        p.current_price, coupons, d_cfg, free_min, p_cfg, selected_coupon=selected_coupon
    )
    if not selected_coupon and getattr(p, "platform", "") == "myntra":
        if getattr(p, "best_coupon_code", "") and int(getattr(p, "best_coupon_savings", 0) or 0) > 0:
            _csav_c = int(p.best_coupon_savings)
            bill["best_coupon_code"] = str(p.best_coupon_code)
            bill["best_coupon_savings"] = _csav_c
            bill["final_payable"] = max(0, int(p.current_price or 0) - _csav_c + bill["delivery_fee"] + bill["platform_fee"])

    in_stock = [s["size"] for s in sizes if s.get("in_stock")]
    oos = [s["size"] for s in sizes if not s.get("in_stock")]
    if sizes:
        if len(in_stock) == 1 and in_stock[0].lower() in ("one size", "free size") and not oos:
            size_line = "<b>📦 In Stock</b>"
        elif in_stock and oos:
            in_txt = " · ".join(in_stock[:8])
            out_txt = " · ".join(oos[:8])
            size_line = f"<b>📦 Sizes: {html.escape(in_txt)}</b>\n<b>⛔ Unavailable: {html.escape(out_txt)}</b>"
        elif in_stock:
            in_txt = " · ".join(in_stock[:8])
            _is_pack = any(w in in_txt.lower() for w in ("pack", " g", "kg", "ml", "ltr", "gm", "pcs", "gb", "tb"))
            _sz_lbl = "📦 Pack" if _is_pack else "📦 Sizes"
            size_line = f"<b>{_sz_lbl}: {html.escape(in_txt)}</b>"
        else:
            out_txt = " · ".join(oos[:8]) if oos else "All"
            size_line = f"<b>⛔ Unavailable: {html.escape(out_txt)}</b>"
    else:
        size_line = "<b>📦 In Stock</b>"

    sep = "─" * 24
    plat_k = (getattr(p, "platform", "") or "").strip().lower()
    sp_val = f"₹{bill['selling_price']:,}"
    has_cpn = bool(bill["best_coupon_code"] and bill["best_coupon_savings"] > 0)
    rec_rows = [
        f"<b>🧾 {pm['badge']} ORDER BILL</b>",
        f"<b><code>{sep}</code></b>",
    ]
    rec_rows.append(f"<b><code>{html.escape(_receipt_line('Selling Price', sp_val, 24))}</code></b>")
    if has_cpn:
        c_lbl = f"Coupon ({bill['best_coupon_code'][:8]})"
        sav_val = f"-₹{bill['best_coupon_savings']:,}"
        rec_rows.append(f"<b><code>{html.escape(_receipt_line(c_lbl, sav_val, 24))}</code></b>")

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
        f"<b>🎯 Alert Active: {_fmt_price_cond(active_alert.target_price)} · {html.escape(_fmt_size_cond(active_alert.target_size))} · {active_alert.check_interval_min or 5}m</b>\n"
        if active_alert
        else ""
    )

    _hist_badge = ""
    _atl = int(getattr(p, "all_time_low", 0) or 0)
    if getattr(p, "pre_sale_hike", False):
        _hist_badge = "\n\n<b>⚠️ Pre-Sale Hike Detected</b>"
    elif _atl > 0 and p.current_price > 0 and p.current_price <= _atl:
        _hist_badge = "\n\n<b>🏆 ALL-TIME LOW PRICE!</b>"

    if p.mrp and p.mrp > p.current_price:
        price_hdr = f"<b>🏷️ ₹{p.current_price:,}</b> <s>₹{p.mrp:,}</s> <b>· {p.discount_pct}% OFF</b>{_hist_badge}"
    else:
        price_hdr = f"<b>🏷️ ₹{p.current_price:,}</b>{_hist_badge}"

    _br_raw = (p.brand or "").strip()
    if _br_raw and not title_clean.lower().startswith(_br_raw.lower()):
        full_title = f"{_br_raw.upper()} {title_clean}"
    else:
        full_title = title_clean

    col_part = f"{col_line}\n" if col_line else ""
    al_part = f"\n{al_badge}" if al_badge else ""
    return (
        f"<b>{pm['icon']} {pm['badge']}</b>\n\n"
        f"<b>{html.escape(full_title)}</b>\n\n"
        f"{col_part}"
        f"{price_hdr}\n\n"
        f"{size_line}\n\n"
        f"{receipt_block}\n"
        f"{al_part}"
        f"<b>⏱️ {checked_ist}{f' · ⚡ {scrape_sec:.1f}s' if scrape_sec > 0 else ''}</b>"
    )


def product_keyboard(p: Product, active_alert: Optional[Alert] = None, coupon_code: str = "") -> InlineKeyboardMarkup:
    eff_plat = getattr(p, "platform", "") or detect_platform(getattr(p, "url", "")) or "ajio"
    pm = get_platform_meta(eff_plat)
    sizes = json.loads(p.sizes_json or "[]")
    coupons = json.loads(p.coupons_json or "[]")
    colors = json.loads(getattr(p, "colors_json", "[]") or "[]")
    is_oos = is_product_out_of_stock(sizes)
    has_coupons = bool(coupons)
    lid = _logo_id(eff_plat)
    col_row = [
        styled_btn(f"🎨 Colours ({len(colors)})", callback_data=f"colors:{p.id}", style="primary"),
        styled_btn("⚖️ Compare Stores", callback_data=f"cmp:{p.id}", style="primary"),
    ] if len(colors) > 1 else [styled_btn("⚖️ Compare Stores", callback_data=f"cmp:{p.id}", style="primary")]
    rm_lbl = "🔕 Stop & Remove" if active_alert else "🗑️ Remove"
    buy_url = _wrap_affiliate_url(p.url, eff_plat)
    hist_url = _build_history_url(p.id)
    if is_oos:
        al_btn = (
            styled_btn(f"✅ Active ({active_alert.check_interval_min or 5}m) · Edit", callback_data=f"al_mg:{active_alert.id}", style="success")
            if active_alert
            else styled_btn("🔔 Notify Back in Stock", callback_data=f"al_start:{p.id}", style="success")
        )
        rows = [[al_btn]]
        if hist_url:
            rows.append([
                styled_btn("📈 Price History", web_app_url=hist_url, style="primary"),
                styled_btn("📊 Insights", callback_data=f"p_stats:{p.id}:0", style="primary"),
            ])
        else:
            rows.append([styled_btn("📊 Insights", callback_data=f"p_stats:{p.id}:0", style="primary")])
        rows.append(col_row)
        rows.extend([
            [styled_btn("🔄 Refresh Live", callback_data=f"refresh:{p.id}", style="primary"),
             styled_btn(f"View on {pm['name']}" if lid else f"🛒 View on {pm['name']}", url=buy_url, style="primary", icon_custom_emoji_id=lid)],
            [styled_btn(rm_lbl, callback_data=f"untrack:{p.id}", style="danger"),
             styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
        ])
        return InlineKeyboardMarkup(rows)

    al_btn = (
        styled_btn(f"✅ Active ({active_alert.check_interval_min or 5}m)", callback_data=f"al_mg:{active_alert.id}", style="success")
        if active_alert
        else styled_btn("🔔 Set Alert", callback_data=f"al_start:{p.id}", style="primary")
    )
    buy_btn = styled_btn(f"Buy on {pm['name']}" if lid else f"🛒 Buy on {pm['name']}", url=buy_url, style="success", icon_custom_emoji_id=lid)
    rows = [[buy_btn, styled_btn("📈 Chart", web_app_url=hist_url, style="primary")]] if hist_url else [[buy_btn]]

    mid_row = []
    if has_coupons:
        c_cnt = len(coupons)
        _has_bank = any(c.get("is_bank_offer") for c in coupons)
        if _has_bank or eff_plat in ("flipkart", "amazon"):
            c_lbl = f"💳 Offers ({c_cnt})" if c_cnt > 1 else "💳 Bank Offer"
        else:
            c_lbl = f"🎟️ Coupons ({c_cnt})" if c_cnt > 1 else "🎟️ Coupon"
        mid_row.append(styled_btn(c_lbl, callback_data=f"bill:{p.id}", style="primary"))
    mid_row.append(styled_btn("📊 Insights", callback_data=f"p_stats:{p.id}:0", style="primary"))
    rows.append(mid_row)
    rows.append([al_btn, styled_btn("🔄 Refresh", callback_data=f"refresh:{p.id}", style="primary")])
    rows.append(col_row)
    rows.append([
        styled_btn(rm_lbl, callback_data=f"untrack:{p.id}", style="danger"),
        styled_btn("🏠 Home", callback_data="menu:home", style="primary"),
    ])
    return InlineKeyboardMarkup(rows)


def _render_color_picker_rich_bundle(p: Product) -> Tuple[str, str, InlineKeyboardMarkup]:
    """Returns (rich_html_table, fallback_html, keyboard) in clean DMRX ALERT minimal style."""
    colors = json.loads(getattr(p, "colors_json", "[]") or "[]")
    sizes = json.loads(getattr(p, "sizes_json", "[]") or "[]")
    cur_oos = is_product_out_of_stock(sizes)
    cur_col = getattr(p, "color", "") or "Current"
    eff_plat = getattr(p, "platform", "") or detect_platform(getattr(p, "url", "")) or "ajio"
    pm = get_platform_meta(eff_plat)

    if not colors:
        empty_kb = InlineKeyboardMarkup([
            [styled_btn("← Back", callback_data=f"back_p:{p.id}", style="primary"),
             styled_btn("Home", callback_data="menu:home", style="primary")]
        ])
        empty_msg = "<b>No other colours available for this product.</b>"
        return "", empty_msg, empty_kb

    rows = []
    btns = []
    tbl_rows = ["<tr><th><b>Colour</b></th><th><b>Status</b></th></tr>"]
    fb_lines = []

    _junk_c = {"image", "img", "photo", "picture", "thumbnail", "swatch", "product", "product image", "current", "default", "na", "none"}
    _db_col_map: Dict[str, str] = {}
    try:
        _c_skus = [str(c.get("sku") or "").strip() for c in colors[:16] if isinstance(c, dict) and c.get("sku")]
        if _c_skus:
            _cdb = SessionLocal()
            try:
                for _sp in _cdb.query(Product.sku, Product.color).filter(Product.sku.in_(_c_skus)).all():
                    _scn = str(_sp[1] or "").strip()
                    if _scn and _scn.lower() not in _junk_c and not _scn.lower().startswith("colour "):
                        _db_col_map[str(_sp[0] or "").lower()] = _scn
            finally:
                _cdb.close()
    except Exception:
        pass
    for idx, c in enumerate(colors[:16]):
        _c_sku_l = str(c.get("sku") or "").lower()
        is_sel = (_c_sku_l == (p.sku or "").lower()) or bool(c.get("selected"))
        raw_cn = str(c.get("color") or "").strip()
        if (not raw_cn or raw_cn.lower() in _junk_c or raw_cn.lower().startswith("colour ")) and _c_sku_l in _db_col_map:
            raw_cn = _db_col_map[_c_sku_l]
        if not raw_cn or raw_cn.lower() in _junk_c or raw_cn.lower().startswith("image"):
            raw_cn = cur_col if (is_sel and cur_col and cur_col.lower() not in _junk_c) else f"Colour {idx + 1}"
        cname = raw_cn[:22]
        c_stock = (not cur_oos) if is_sel else c.get("in_stock")

        if c_stock is True:
            st_txt = "🟢 In Stock"
            lbl = f"✓ {cname}" if is_sel else f"🟢 {cname}"
            btn_style = "success" if is_sel else "primary"
        elif c_stock is False:
            st_txt = "⛔ Sold Out"
            lbl = f"✓ {cname}" if is_sel else f"🔴 {cname}"
            btn_style = "danger"
        else:
            st_txt = "Tap to check"
            lbl = f"✓ {cname}" if is_sel else cname
            btn_style = "success" if is_sel else "primary"

        btns.append(styled_btn(lbl[:24], callback_data=f"pick_col:{p.id}:{idx}", style=btn_style))

        name_cell = f"✓ {html.escape(cname)}" if is_sel else html.escape(cname)
        tbl_rows.append(
            f"<tr><td><b>{name_cell}</b></td><td><b>{st_txt}</b></td></tr>"
        )
        fb_lines.append(f"<b>{name_cell}  ·  {st_txt}</b>")

    for i in range(0, len(btns), 2):
        rows.append(btns[i : i + 2])
    if len(colors) > 1:
        rows.append([styled_btn(f"⚡ Check All {len(colors)} Colours", callback_data=f"track_all_col:{p.id}", style="success")])
    rows.append([
        styled_btn("← Back", callback_data=f"back_p:{p.id}", style="primary"),
        styled_btn("🏠 Home", callback_data="menu:home", style="primary"),
    ])

    _clean_t = p.title or ""
    if p.brand and _clean_t.lower().startswith(p.brand.lower()):
        _clean_t = _clean_t[len(p.brand):].lstrip(" -·:|")
    _disp_t = (_clean_t[:60].rsplit(" ", 1)[0] + "…") if len(_clean_t) > 60 else _clean_t
    rich_html = (
        f"<p><b>🎨 COLOURS  ·  {len(colors)} AVAILABLE</b></p>"
        f"<p><b>{pm['icon']} {html.escape(p.brand.upper())} — {html.escape(_disp_t)}</b></p>"
        f"<p><b>{html.escape(pm['name'])}  ·  Selected: {html.escape(cur_col)}</b></p>"
        f"<table>{''.join(tbl_rows)}</table>"
        f"<p><b>Tap any colour below to view live price &amp; sizes.</b></p>"
    )
    fallback_html = (
        f"<b>🎨 COLOURS  ·  {len(colors)} AVAILABLE</b>\n"
        f"<b>{pm['icon']} {html.escape(p.brand.upper())} — {html.escape(_disp_t)}</b>\n"
        f"<b>{html.escape(pm['name'])}  ·  Selected: {html.escape(cur_col)}</b>\n\n"
        f"<blockquote>" + "\n".join(fb_lines) + "</blockquote>\n"
        f"<b>Tap any colour below to view live price &amp; sizes.</b>"
    )
    return rich_html, fallback_html, InlineKeyboardMarkup(rows)


def _render_color_picker(p: Product) -> Tuple[str, InlineKeyboardMarkup]:
    _, fb, kb = _render_color_picker_rich_bundle(p)
    return fb, kb


def _strike_text(val: str) -> str:
    """Applies Unicode strikethrough so MRP renders crossed-out inside Telegram Rich Tables on all clients."""
    return "".join(ch + "\u0336" for ch in str(val))


def format_product_card_rich(
    p: Product,
    db=None,
    selected_coupon: str = "",
    active_alert: Optional[Alert] = None,
    scrape_sec: float = 0.0,
) -> str:
    """Clean, Minimal Executive Product Card: Crisp Spec Table + Scrape Time + Conditional Coupon/Colour."""
    if not scrape_sec or scrape_sec <= 0:
        scrape_sec = _LAST_SCRAPE_SEC.get(getattr(p, "id", 0), 0.0)
    sizes = json.loads(p.sizes_json or "[]")
    coupons = json.loads(p.coupons_json or "[]")
    colors = json.loads(getattr(p, "colors_json", "[]") or "[]")
    col_name = getattr(p, "color", "") or ""
    is_oos = is_product_out_of_stock(sizes)
    checked_ist = datetime.now(IST).strftime("%I:%M %p IST")
    dur_tag = f"  ·  ⚡ {scrape_sec:.1f}s" if scrape_sec and scrape_sec > 0 else ""

    pm = get_platform_meta(getattr(p, "platform", "") or detect_platform(getattr(p, "url", "")) or "ajio")
    header = (
        f"<p><b>{pm['icon']} {html.escape(p.title[:78])}</b></p>"
        f"<p><b>{html.escape(pm['name'])}  ·  {html.escape(p.brand.upper())}</b></p>"
    )

    if is_oos:
        out_txt = ", ".join(s["size"] for s in sizes[:10]) or "All Sizes"
        rows = [
            "<tr><th><b>Detail</b></th><th><b>Status</b></th></tr>",
            f"<tr><td><b>Stock</b></td><td><b>⛔ Sold Out</b></td></tr>",
        ]
        if p.current_price and p.current_price != p.mrp:
            rows.append(f"<tr><td><b>Last Price</b></td><td><b>₹{p.current_price:,}</b></td></tr>")
        if out_txt.lower() not in ("one size", "free size"):
            rows.append(f"<tr><td><b>Sold Out</b></td><td><b>{html.escape(out_txt)}</b></td></tr>")
        if col_name or len(colors) > 1:
            c_txt = f"{col_name or 'Default'}" + (f" (+{len(colors) - 1} more)" if len(colors) > 1 else "")
            rows.append(f"<tr><td><b>Colour</b></td><td><b>🎨 {html.escape(c_txt)}</b></td></tr>")
        if active_alert:
            rows.append(f"<tr><td><b>Alert</b></td><td><b>🟢 Active ({active_alert.check_interval_min or 5}m)</b></td></tr>")
        return f"{header}<table>{''.join(rows)}</table><p><b>⏱️ {checked_ist}{dur_tag}</b></p>"

    d_cfg, free_min, p_cfg = _plat_fees(db, getattr(p, "platform", ""), getattr(p, "url", ""))
    bill = calculate_final_bill(
        p.current_price, coupons, d_cfg, free_min, p_cfg, selected_coupon=selected_coupon
    )
    in_stock = [s["size"] for s in sizes if s.get("in_stock")]
    oos = [s["size"] for s in sizes if not s.get("in_stock")]
    if len(in_stock) == 1 and in_stock[0].lower() in ("one size", "free size") and not oos:
        stock_val = "📦 In Stock"
    elif in_stock:
        stock_val = f"📦 {' · '.join(in_stock[:8])}"
    else:
        stock_val = "📦 In Stock"

    deal_badge = " 🔥" if p.discount_pct >= 50 else (" ✨" if p.discount_pct >= 30 else "")
    disc_txt = f" ({p.discount_pct}% OFF){deal_badge}" if p.discount_pct > 0 else ""

    rows = [
        "<tr><th><b>Detail</b></th><th><b>Info</b></th></tr>",
    ]
    rows.append(f"<tr><td><b>🔥 Price</b></td><td><b>{_strike_text(f'₹{p.mrp:,}') + '  ' if (p.mrp and p.mrp > bill['selling_price']) else ''}₹{bill['selling_price']:,}{disc_txt}</b></td></tr>")
    rows.append(f"<tr><td><b>Stock</b></td><td><b>{html.escape(stock_val)}</b></td></tr>")
    if oos:
        rows.append(f"<tr><td><b>⛔ Unavailable</b></td><td><b>{html.escape(', '.join(oos[:8]))}</b></td></tr>")
    if col_name or len(colors) > 1:
        c_txt = f"{col_name or 'Default'}" + (f" (+{len(colors) - 1} more)" if len(colors) > 1 else "")
        rows.append(f"<tr><td><b>Colour</b></td><td><b>🎨 {html.escape(c_txt)}</b></td></tr>")

    # Show Coupon ONLY when product actually has scraped coupons
    if coupons:
        if bill["best_coupon_code"] and bill["best_coupon_savings"] > 0:
            rows.append(
                f"<tr><td><b>Coupon</b></td><td><b>🎟️ {html.escape(bill['best_coupon_code'][:16])} (-₹{bill['best_coupon_savings']:,})</b></td></tr>"
            )
        else:
            rows.append(f"<tr><td><b>Coupons</b></td><td><b>🎟️ {len(coupons)} available (tap below)</b></td></tr>")

    if bill["delivery_fee"] > 0:
        rows.append(f"<tr><td><b>Delivery</b></td><td><b>₹{bill['delivery_fee']}</b></td></tr>")
    if bill["platform_fee"] > 0:
        rows.append(f"<tr><td><b>Platform Fee</b></td><td><b>₹{bill['platform_fee']}</b></td></tr>")
    if bill["final_payable"] != bill["selling_price"]:
        rows.append(f"<tr><td><b>✅ Final Payable</b></td><td><b>₹{bill['final_payable']:,}</b></td></tr>")

    if active_alert:
        rows.append(
            f"<tr><td><b>Alert</b></td><td><b>🔔 {_fmt_price_cond(active_alert.target_price)} · {active_alert.check_interval_min or 5}m</b></td></tr>"
        )

    return f"{header}<table>{''.join(rows)}</table><p><b>⏱️ {checked_ist}{dur_tag}</b></p>"


def _render_logs_rich_bundle(filter_mode: str = "all", page: int = 0) -> Tuple[str, str, InlineKeyboardMarkup]:
    """Returns clean multi-card Logs UI with exact reasons and Delhi IST timestamps."""
    fallback_html, kb = _render_logs_viewer(filter_mode, page)
    return "", fallback_html, kb


def _render_status_rich_bundle(chat_id: int) -> Tuple[str, str, InlineKeyboardMarkup]:
    """Returns (rich_html_table, fallback_html, keyboard) for 📡 Live Status (ALL BOLD)."""
    fallback_html, kb = _render_status_dashboard(chat_id)
    db = SessionLocal()
    try:
        watches = db.query(UserWatch).filter(UserWatch.chat_id == chat_id).all()
        active_alerts = db.query(Alert).filter(Alert.chat_id == chat_id, Alert.is_active == True).count()
        t_rows = ["<tr><th><b>Product</b></th><th><b>Status</b></th><th><b>Alert</b></th><th><b>Checked</b></th></tr>"]
        for w in watches[:12]:
            p = w.product
            if not p:
                continue
            sizes = json.loads(p.sizes_json or "[]")
            col_s = f" [{p.color}]" if getattr(p, "color", "") else ""
            st = "⛔ Sold Out" if is_product_out_of_stock(sizes) else f"🟢 ₹{p.final_payable:,}"
            al = _get_user_alert(db, chat_id, p.id)
            al_s = f"🔔 {al.check_interval_min or 5}m" if al else "⏸️ Off"
            t_rows.append(
                f"<tr>"
                f"<td><b>{get_platform_meta(getattr(p, 'platform', 'ajio'))['icon']} {html.escape((p.brand + col_s)[:24])}</b></td>"
                f"<td><b>{st}</b></td>"
                f"<td><b>{al_s}</b></td>"
                f"<td><b>{_time_ago(p.last_checked_at)}</b></td>"
                f"</tr>"
            )
    finally:
        db.close()

    last_run = _time_ago(MONITOR_STATS.get("last_run_at"))
    uptime = _time_ago(MONITOR_STATS.get("started_at"))
    ok_cnt = MONITOR_STATS.get("total_ok", 0)
    err_cnt = MONITOR_STATS.get("total_err", 0)
    tbl = f"<table>{''.join(t_rows)}</table>" if len(t_rows) > 1 else "<p><b>No products tracked yet.</b></p>"
    rich_html = (
        f"<p><b>📡 LIVE MONITOR STATUS</b></p>"
        f"<p><b>🟢 Running: {uptime}  |  🔄 Last Check: {last_run}</b></p>"
        f"<p><b>✅ OK: {ok_cnt}  |  ❌ Errors: {err_cnt}  |  🔔 Active Alerts: {active_alerts}</b></p>"
        f"{tbl}"
    )
    return rich_html, fallback_html, kb


async def _send_product_card(bot, chat_id: int, p: Product, db, selected_coupon: str = "", delete_msg=None, keep_prev: bool = False, scrape_sec: float = 0.0):
    al = _get_user_alert(db, chat_id, p.id)
    if scrape_sec <= 0:
        _meta = getattr(p, "_last_log_meta", None) or {}
        _m_dur = re.search(r"\(([\d.]+)s\)", str(_meta.get("details") or ""))
        if _m_dur:
            try:
                scrape_sec = float(_m_dur.group(1))
            except Exception:
                pass
    fallback_html = format_product_card(p, db=db, selected_coupon=selected_coupon, active_alert=al, scrape_sec=scrape_sec)
    rich_html = format_product_card_rich(p, db=db, selected_coupon=selected_coupon, active_alert=al, scrape_sec=scrape_sec)
    _c_list = json.loads(p.coupons_json or "[]")
    _d_c, _fm_c, _p_c = _plat_fees(db, getattr(p, "platform", ""), getattr(p, "url", ""))
    _b_c = calculate_final_bill(p.current_price, _c_list, _d_c, _fm_c, _p_c, selected_coupon=selected_coupon)
    _best_code = _b_c.get("best_coupon_code", "") if _b_c.get("best_coupon_savings", 0) > 0 else ""
    kb = product_keyboard(p, active_alert=al, coupon_code=_best_code)
    eff_plat = getattr(p, "platform", "") or detect_platform(getattr(p, "url", "")) or "ajio"
    img = _upgrade_ajio_image_hd(p.image_url or "") if eff_plat == "ajio" else (p.image_url or "")
    if not keep_prev:
        await _cleanup_ui_msgs(bot, chat_id)
    if delete_msg:
        try:
            await delete_msg.delete()
        except Exception:
            pass
    if img.startswith("http") and len(fallback_html) <= 1020:
        try:
            ph = await bot.send_photo(
                chat_id=chat_id,
                photo=img,
                caption=fallback_html,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            if not keep_prev:
                _track_ui_msg(chat_id, ph.message_id)
            return
        except Exception as exc:
            logger.debug("Unified send_photo failed, falling back to rich text card: %s", exc)
    await _send_rich_html(bot, chat_id, rich_html, fallback_html, reply_markup=kb, clean_prev=False, track_ui=not keep_prev)






def _mark_alert_notif_msg(chat_id: int, msg_id: Optional[int]) -> None:
    if not chat_id or not msg_id:
        return
    ALERT_NOTIF_MSGS.add((int(chat_id), int(msg_id)))
    if len(ALERT_NOTIF_MSGS) > 2500:
        for _ in range(500):
            try:
                ALERT_NOTIF_MSGS.pop()
            except KeyError:
                break


def _is_alert_notif_msg(msg) -> bool:
    """Returns True if `msg` is a live alert notification that must NEVER be edited or erased."""
    if msg is None:
        return False
    cid = getattr(msg, "chat_id", None)
    mid = getattr(msg, "message_id", None)
    if cid and mid and (int(cid), int(mid)) in ALERT_NOTIF_MSGS:
        return True
    txt = (getattr(msg, "caption", None) or getattr(msg, "text", None) or "").strip()
    if not txt:
        return False
    if "🔔 Alert #" in txt or txt.startswith("🚨 "):
        if cid and mid:
            _mark_alert_notif_msg(cid, mid)
        return True
    return False


def _track_ui_msg(chat_id: int, msg_id: Optional[int]) -> None:
    if not chat_id or not msg_id:
        return
    if (int(chat_id), int(msg_id)) in ALERT_NOTIF_MSGS:
        return
    lst = LAST_UI_MSGS.setdefault(chat_id, [])
    if msg_id not in lst:
        lst.append(msg_id)
    if len(lst) > 12:
        del lst[:-12]


async def _cleanup_ui_msgs(bot, chat_id: int, keep_msg_id: Optional[int] = None) -> None:
    """Concurrently deletes previous bot UI messages (zero sequential lag, never deletes alert notifications)."""
    ids = list(LAST_UI_MSGS.get(chat_id) or [])
    if not ids:
        return
    to_delete = [
        mid for mid in ids
        if not (keep_msg_id and mid == keep_msg_id)
        and (int(chat_id), int(mid)) not in ALERT_NOTIF_MSGS
    ]
    LAST_UI_MSGS[chat_id] = [keep_msg_id] if (keep_msg_id and keep_msg_id in ids) else []
    if not to_delete:
        return

    async def _del_one(mid: int):
        try:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception:
            pass

    await asyncio.gather(*(_del_one(m) for m in to_delete), return_exceptions=True)


def _cleanup_ui_bg(bot, chat_id: int, keep_msg_id: Optional[int] = None) -> None:
    """Fire-and-forget background cleanup so the user sees the new screen instantly."""
    try:
        asyncio.create_task(_cleanup_ui_msgs(bot, chat_id, keep_msg_id=keep_msg_id))
    except Exception:
        pass


async def _navigate_rich(
    bot,
    chat_id: int,
    msg,
    rich_html: str,
    fallback_html: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    """Instant in-place screen navigation (~3x faster than delete+send) with background cleanup of stale photos/cards.
    Never edits or deletes live alert notifications — always opens target screens in a fresh message below."""
    if msg is not None and not _is_alert_notif_msg(msg):
        if getattr(msg, "photo", None):
            if fallback_html and len(fallback_html) <= 1020:
                await _edit_card(msg, fallback_html, reply_markup)
                return
        else:
            _track_ui_msg(chat_id, msg.message_id)
            _cleanup_ui_bg(bot, chat_id, keep_msg_id=msg.message_id)
            await _edit_rich_html(msg, rich_html, fallback_html, reply_markup)
            return
    await _send_rich_html(bot, chat_id, rich_html, fallback_html, reply_markup=reply_markup)


async def _run_with_spinner(bot, chat_id: int, msg, frames: List[str], coro, done_text: Optional[str] = None):
    """Runs an async coroutine with monotonic progress (never loops back to 10%/20%; 100% only on completion)."""
    stop_evt = asyncio.Event()

    async def _animate():
        try:
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception:
            pass
        idx = 1
        step_delays = (1.4, 1.8, 2.2, 2.6, 3.0)
        while not stop_evt.is_set():
            delay = step_delays[min(idx - 1, len(step_delays) - 1)] if idx < len(frames) else 4.0
            try:
                await asyncio.wait_for(stop_evt.wait(), timeout=delay)
                break
            except asyncio.TimeoutError:
                pass
            if stop_evt.is_set():
                break
            if idx < len(frames) and msg is not None:
                frame_txt = frames[idx]
                idx += 1
                try:
                    await msg.edit_text(frame_txt, parse_mode=ParseMode.HTML)
                except Exception:
                    pass
            else:
                # Hold at the last stage (never reset/loop back) and keep typing indicator alive
                try:
                    await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
                except Exception:
                    pass

    anim_task = asyncio.create_task(_animate())
    ok = False
    try:
        res = await coro
        ok = True
        return res
    finally:
        stop_evt.set()
        anim_task.cancel()
        try:
            await anim_task
        except BaseException:
            pass
        if ok and done_text and msg is not None:
            try:
                await msg.edit_text(done_text, parse_mode=ParseMode.HTML)
            except Exception:
                pass


async def _send_ui_text(
    bot,
    chat_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    clean_prev: bool = True,
) -> Optional[int]:
    if clean_prev:
        _cleanup_ui_bg(bot, chat_id)
    msg = await bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode=ParseMode.HTML,
        reply_markup=reply_markup,
    )
    _track_ui_msg(chat_id, msg.message_id)
    return msg.message_id


async def _send_rich_html(
    bot,
    chat_id: int,
    rich_html: str,
    fallback_html: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    clean_prev: bool = True,
    track_ui: bool = True,
) -> Optional[int]:
    """Sends a native Telegram Bot API 10.1+ Rich Message (real bordered <table>) with automatic HTML fallback."""
    if clean_prev:
        _cleanup_ui_bg(bot, chat_id)
    if TELEGRAM_BOT_TOKEN and rich_html:
        try:
            payload: Dict[str, Any] = {
                "chat_id": chat_id,
                "rich_message": {"html": rich_html},
            }
            if reply_markup is not None:
                payload["reply_markup"] = reply_markup.to_dict()
            client = _get_http_client()
            resp = await client.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendRichMessage",
                json=payload,
                timeout=4.5,
            )
            if resp.status_code == 200:
                data = resp.json()
                if data.get("ok"):
                    mid = (data.get("result") or {}).get("message_id")
                    if track_ui and mid:
                        _track_ui_msg(chat_id, mid)
                    return mid
            logger.debug("sendRichMessage fallback (%s): %s", resp.status_code, resp.text[:160])
        except Exception as exc:
            logger.debug("sendRichMessage error fallback: %s", str(exc).replace(TELEGRAM_BOT_TOKEN, "***"))
    msg = await bot.send_message(
        chat_id=chat_id,
        text=fallback_html,
        parse_mode=ParseMode.HTML,
        reply_markup=reply_markup,
    )
    if track_ui:
        _track_ui_msg(chat_id, msg.message_id)
    return msg.message_id


async def _edit_rich_html(
    msg,
    rich_html: str,
    fallback_html: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> bool:
    """Edits an existing message into a Telegram Bot API 10.1+ Rich Message with automatic HTML fallback.
    If `msg` is a live alert notification, sends a new message instead of overwriting it."""
    if _is_alert_notif_msg(msg):
        sent = await msg.reply_text(fallback_html, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        if sent:
            _track_ui_msg(msg.chat_id, sent.message_id)
        return False
    if TELEGRAM_BOT_TOKEN and rich_html and msg is not None and not (getattr(msg, "photo", None)):
        try:
            payload: Dict[str, Any] = {
                "chat_id": msg.chat_id,
                "message_id": msg.message_id,
                "rich_message": {"html": rich_html},
            }
            if reply_markup is not None:
                payload["reply_markup"] = reply_markup.to_dict()
            client = _get_http_client()
            resp = await client.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/editMessageText",
                json=payload,
                timeout=4.5,
            )
            if resp.status_code == 200:
                data = resp.json()
                if data.get("ok") or "not modified" in str(data.get("description", "")).lower():
                    return True
            logger.debug("editRichMessage fallback (%s): %s", resp.status_code, resp.text[:160])
        except Exception as exc:
            logger.debug("editRichMessage error fallback: %s", str(exc).replace(TELEGRAM_BOT_TOKEN, "***"))
    await _edit_card(msg, fallback_html, reply_markup)
    return False


async def _edit_card(msg, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None):
    """Safely edits either a photo caption or a text message; guards 1024-char photo caption limit.
    Never overwrites a live alert notification — replies in a new message instead."""
    if _is_alert_notif_msg(msg):
        sent = await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
        if sent:
            _track_ui_msg(msg.chat_id, sent.message_id)
        return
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
    opts = [(5, "5 min"), (15, "15 min"), (30, "30 min"), (60, "60 min")]
    row1 = [styled_btn(f"{'✓ ' if m == current_min else ''}{lbl}", callback_data=f"speed:{m}", style="success" if m == current_min else "primary") for m, lbl in opts[:2]]
    row2 = [styled_btn(f"{'✓ ' if m == current_min else ''}{lbl}", callback_data=f"speed:{m}", style="success" if m == current_min else "primary") for m, lbl in opts[2:]]
    return InlineKeyboardMarkup([
        row1,
        row2,
        [styled_btn("✏️ Custom Interval", callback_data="speed:custom", style="primary")],
        [styled_btn("← Settings", callback_data="menu:settings", style="primary"),
         styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
    ])


# ==================== 3-STEP ALERT WIZARD & ALERT MANAGER ====================
def _fmt_price_cond(target_price: Optional[int]) -> str:
    if target_price == -1:
        return "🎟️ Any New Coupon"
    return "Any Price (On Stock)" if (not target_price or target_price <= 0) else f"≤ ₹{target_price:,}"


def _fmt_size_cond(target_size: Optional[str]) -> str:
    if not target_size or target_size.upper() == "ALL":
        return "Any Size (All)"
    parts = [x.strip() for x in str(target_size).split(",") if x.strip()]
    if len(parts) > 1:
        return "Sizes " + ", ".join(parts)
    return f"Size {parts[0]}" if parts else "Any Size (All)"


def _format_alert_coupons_block(p: Product, db=None) -> Tuple[dict, str, str, str]:
    """Computes live eligible coupons & final payable for Alert Setup and Alert Triggered cards."""
    coupons = json.loads(getattr(p, "coupons_json", "[]") or "[]")
    d_cfg, free_min_cfg, p_cfg = _plat_fees(db, getattr(p, "platform", ""), getattr(p, "url", ""))
    bill = calculate_final_bill(p.current_price, coupons, d_cfg, free_min_cfg, p_cfg)
    evs = bill.get("evaluated_coupons") or []

    elig_disc = [ev for ev in evs if ev.get("eligible") and not ev.get("is_free_deliv") and int(ev.get("savings") or 0) > 0]
    elig_disc.sort(key=lambda x: -int(x.get("savings") or 0))
    elig_free = [ev for ev in evs if ev.get("eligible") and ev.get("is_free_deliv")]

    best_code = bill.get("best_coupon_code", "") if int(bill.get("best_coupon_savings") or 0) > 0 else ""

    if not elig_disc and not elig_free:
        return bill, "", "", best_code

    rich_lines = ["<p><b>AVAILABLE COUPONS NOW</b></p><table><tr><th><b>Coupon</b></th><th><b>You Pay</b></th></tr>"]
    fb_lines = ["<b>AVAILABLE COUPONS NOW</b>"]
    plat_fee = int(bill.get("platform_fee") or 0)
    deliv_fee = int(bill.get("delivery_fee") or 0)

    for ev in elig_disc[:5]:
        code = html.escape(str(ev.get("code") or ""))
        sav = int(ev.get("savings") or 0)
        fp = max(0, int(p.current_price) - sav) + plat_fee + deliv_fee
        rich_lines.append(f"<tr><td><b><code>{code}</code> (-₹{sav:,})</b></td><td><b>₹{fp:,}</b></td></tr>")
        fb_lines.append(f"<b>• <code>{code}</code> (-₹{sav:,}) → Final ₹{fp:,}</b>")

    for ev in elig_free[:2]:
        code = html.escape(str(ev.get("code") or ""))
        rich_lines.append(f"<tr><td><b><code>{code}</code></b></td><td><b>Free Delivery</b></td></tr>")
        fb_lines.append(f"<b>• <code>{code}</code> — Free Delivery</b>")

    rich_lines.append("</table>")
    return bill, "".join(rich_lines), "\n".join(fb_lines), best_code


async def _prompt_alert_price_step(reply_fn, chat_id: int, p: Product, edit_aid: int = 0, bot=None, msg=None):
    PENDING_INPUT[chat_id] = {"mode": "alert_price", "product_id": p.id, "edit_aid": edit_aid}
    below_cur = max(1, int(p.current_price or 1) - 1)
    p10 = max(1, int(round(p.current_price * 0.90)))
    p20 = max(1, int(round(p.current_price * 0.80)))
    prefix = f"al_ep:{edit_aid}" if edit_aid else f"al_p:{p.id}"
    kb = InlineKeyboardMarkup(
        [
            [styled_btn(f"📉 Below Live (< ₹{p.current_price:,})", callback_data=f"{prefix}:{below_cur}", style="success")],
            [styled_btn(f"📉 -10% · ≤ ₹{p10:,}", callback_data=f"{prefix}:{p10}", style="primary"),
             styled_btn(f"📉 -20% · ≤ ₹{p20:,}", callback_data=f"{prefix}:{p20}", style="primary")],
            [styled_btn("⚡ Any Price (On Stock)", callback_data=f"{prefix}:0", style="primary")],
            [styled_btn("🎟️ Coupon Alert (New / Extra Off)", callback_data=f"{prefix}:-1", style="success")],
            [styled_btn(f"🛒 Open on {get_platform_meta(getattr(p, 'platform', 'ajio'))['name']}", url=p.url, style="primary"),
             styled_btn("✕ Cancel", callback_data="cfg:cancel", style="danger")],
        ]
    )
    _cdb = SessionLocal()
    try:
        bill, coup_rich, coup_fb, best_code = _format_alert_coupons_block(p, _cdb)
    finally:
        _cdb.close()

    hdr = "🎯 EDIT TARGET PRICE" if edit_aid else "🎯 ALERT SETUP · STEP 1/3"
    pname = f"{p.brand} — {p.title[:40]}"
    t_rows = []
    t_rows.append(f"<tr><td><b>🔥 Live Price</b></td><td><b>₹{p.current_price:,}</b></td></tr>")
    if best_code:
        t_rows.append(f"<tr><td><b>🎟️ Best Coupon</b></td><td><b>{html.escape(best_code)} (-₹{bill['best_coupon_savings']:,})</b></td></tr>")
    t_rows.append(f"<tr><td><b>🧾 Final Payable</b></td><td><b>₹{bill['final_payable']:,}</b></td></tr>")

    rich = (
        f"<p><b>{hdr}</b></p>"
        f"<p><b>{html.escape(pname)}</b></p>"
        f"<table><tr><th><b>Detail</b></th><th><b>Value</b></th></tr>{''.join(t_rows)}</table>"
        f"{coup_rich}"
        f"<p><b>Tap Below Live, pick a % drop, or type any amount (e.g. 999 or &lt;1000).</b></p>"
    )
    fb_parts = [f"<b>{hdr}</b>", f"<b>{html.escape(pname)}</b>"]
    fb_parts.append(f"<b>🔥 Price: ₹{p.current_price:,}</b>")
    fb_parts.append(f"<b>🧾 Final Payable: ₹{bill['final_payable']:,}</b>")
    if coup_fb:
        fb_parts.append(coup_fb)
    fb_parts.append("<b>Tap Below Live, pick a % drop, or type any amount (e.g. <code>999</code> or <code>&lt;1000</code>).</b>")
    fb = "\n".join(fb_parts)

    if bot is not None and msg is not None:
        await _navigate_rich(bot, chat_id, msg, rich, fb, kb)
    elif bot is not None:
        await _send_rich_html(bot, chat_id, rich, fb, reply_markup=kb)
    else:
        await reply_fn(fb, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _prompt_alert_size_step(reply_fn, p: Product, target_price: int, edit_aid: int = 0, bot=None, chat_id: int = 0, msg=None, preselect: Optional[List[str]] = None):
    sizes = json.loads(p.sizes_json or "[]")
    pk = (int(chat_id or 0), int(p.id), int(edit_aid or 0))
    if preselect is not None:
        sel_list = [x.strip() for x in preselect if x and x.strip().upper() != "ALL"]
        PENDING_SIZE_PICK[pk] = sel_list
    else:
        sel_list = list(PENDING_SIZE_PICK.get(pk) or [])
    sel_set = set(sel_list)

    all_cb = f"al_es:{edit_aid}:ALL" if edit_aid else f"al_sz:{p.id}:{target_price}:ALL"
    rows = [
        [styled_btn("✅ Any Size (All)", callback_data=all_cb, style="success")]
    ]
    sz_btns = []
    for s in sizes[:18]:
        sz = str(s.get("size") or "").strip().replace(":", "").replace(",", "")[:12]
        if not sz:
            continue
        dot = "🟢" if s.get("in_stock") else "🔴"
        is_sel = sz in sel_set
        lbl = f"☑️ {dot} {sz}" if is_sel else f"{dot} {sz}"
        cb = f"al_szt:{p.id}:{target_price}:{edit_aid}:{sz}"
        sz_btns.append(styled_btn(lbl, callback_data=cb, style="success" if is_sel else "primary"))
    for i in range(0, len(sz_btns), 3):
        rows.append(sz_btns[i : i + 3])
    if sel_list:
        sel_preview = ", ".join(sel_list[:5]) + ("…" if len(sel_list) > 5 else "")
        rows.append([
            styled_btn(
                f"✅ Confirm ({sel_preview})",
                callback_data=f"al_szok:{p.id}:{target_price}:{edit_aid}",
                style="success",
            )
        ])
    rows.append([styled_btn(f"🛒 Open on {get_platform_meta(getattr(p, 'platform', 'ajio'))['name']}", url=p.url, style="primary"), styled_btn("✕ Cancel", callback_data="cfg:cancel", style="danger")])
    kb = InlineKeyboardMarkup(rows)

    hdr = "📏 EDIT TARGET SIZES" if edit_aid else "📏 ALERT SETUP · STEP 2/3"
    pname = f"{p.brand} — {p.title[:36]}"
    sel_line = f"Selected: {', '.join(sel_list)}" if sel_list else "Tap 1 or multiple sizes, then Confirm"
    rich = (
        f"<p><b>🔔 {hdr}</b></p>"
        f"<table>"
        f"<tr><th><b>Product</b></th><th><b>Price Rule</b></th></tr>"
        f"<tr><td><b>{html.escape(pname)}</b></td><td><b>{html.escape(_fmt_price_cond(target_price))}</b></td></tr>"
        f"</table>"
        f"<p><b>🟢 In Stock  ·  🔴 Sold Out  ·  {html.escape(sel_line)}</b></p>"
    )
    fb = (
        f"<b>🔔 {hdr}</b>\n"
        f"<b>{html.escape(pname)} · {_fmt_price_cond(target_price)}</b>\n"
        f"<b>🟢 In Stock · 🔴 Sold Out</b>\n"
        f"<b>{html.escape(sel_line)}</b>"
    )
    if bot is not None and msg is not None:
        await _navigate_rich(bot, chat_id, msg, rich, fb, kb)
    elif bot is not None and chat_id:
        await _send_rich_html(bot, chat_id, rich, fb, reply_markup=kb)
    else:
        await reply_fn(fb, parse_mode=ParseMode.HTML, reply_markup=kb)


async def _prompt_alert_time_step(reply_fn, chat_id: int, p: Product, target_price: int, target_size: str, edit_aid: int = 0, bot=None, msg=None):
    clean_sz = (target_size or "ALL").replace(":", "")[:60]
    PENDING_INPUT[chat_id] = {
        "mode": "alert_time",
        "product_id": p.id,
        "target_price": target_price,
        "target_size": clean_sz,
        "edit_aid": edit_aid,
    }
    cb_sz = clean_sz if len(clean_sz) <= 20 else "__PENDING__"
    prefix = f"al_et:{edit_aid}" if edit_aid else f"al_save:{p.id}:{target_price}:{cb_sz}"
    kb = InlineKeyboardMarkup(
        [
            [styled_btn("⚡ 5 min", callback_data=f"{prefix}:5", style="success"),
             styled_btn("⏱️ 15 min", callback_data=f"{prefix}:15", style="primary")],
            [styled_btn("🕐 30 min", callback_data=f"{prefix}:30", style="primary"),
             styled_btn("🕐 60 min", callback_data=f"{prefix}:60", style="primary")],
            [styled_btn(f"🛒 Open on {get_platform_meta(getattr(p, 'platform', 'ajio'))['name']}", url=p.url, style="primary"),
             styled_btn("✕ Cancel", callback_data="cfg:cancel", style="danger")],
        ]
    )
    hdr = "⏱️ EDIT CHECK INTERVAL" if edit_aid else "⏱️ ALERT SETUP · STEP 3/3"
    rich = (
        f"<p><b>⏱️ {hdr}</b></p>"
        f"<table>"
        f"<tr><th><b>Price Rule</b></th><th><b>Size Rule</b></th></tr>"
        f"<tr><td><b>{html.escape(_fmt_price_cond(target_price))}</b></td><td><b>{html.escape(_fmt_size_cond(clean_sz))}</b></td></tr>"
        f"</table>"
        f"<p><b>Select interval or type custom minutes (e.g. 10).</b></p>"
    )
    fb = (
        f"<b>⏱️ {hdr}</b>\n"
        f"<b>{_fmt_price_cond(target_price)} · {_fmt_size_cond(clean_sz)}</b>\n"
        f"<b>Select interval or type custom minutes (e.g. <code>10</code>).</b>"
    )
    if bot is not None and msg is not None:
        await _navigate_rich(bot, chat_id, msg, rich, fb, kb)
    elif bot is not None:
        await _send_rich_html(bot, chat_id, rich, fb, reply_markup=kb)
    else:
        await reply_fn(fb, parse_mode=ParseMode.HTML, reply_markup=kb)


def format_alert_notification_card(p: Product, al: Alert, badge_line: str, db=None) -> str:
    """Option 3 · Full Bold 3D photo caption for live alert notifications (<= 1020 chars)."""
    eff_plat = getattr(p, "platform", "") or detect_platform(getattr(p, "url", "")) or "ajio"
    pm = get_platform_meta(eff_plat)
    sizes = json.loads(p.sizes_json or "[]")
    coupons = json.loads(p.coupons_json or "[]")
    d_cfg, free_min, p_cfg = _plat_fees(db, eff_plat, getattr(p, "url", ""))
    bill = calculate_final_bill(p.current_price, coupons, d_cfg, free_min, p_cfg)

    in_stock = [s["size"] for s in sizes if s.get("in_stock")]
    oos = [s["size"] for s in sizes if not s.get("in_stock")]
    if len(in_stock) == 1 and in_stock[0].lower() in ("one size", "free size") and not oos:
        size_line = "<b>📦 In Stock</b>"
    elif in_stock and oos:
        in_txt = " · ".join(in_stock[:8])
        out_txt = " · ".join(oos[:6])
        size_line = f"<b>📦 Sizes: {html.escape(in_txt)}</b>\n<b>⛔ Unavailable: {html.escape(out_txt)}</b>"
    elif in_stock:
        in_txt = " · ".join(in_stock[:8])
        _is_pack = any(w in in_txt.lower() for w in ("pack", " g", "kg", "ml", "ltr", "gm", "pcs", "gb", "tb"))
        _sz_lbl = "📦 Pack" if _is_pack else "📦 Sizes"
        size_line = f"<b>{_sz_lbl}: {html.escape(in_txt)}</b>"
    else:
        size_line = "<b>📦 In Stock</b>"

    if p.mrp and p.mrp > p.current_price:
        price_line = f"<b>🏷️ ₹{p.current_price:,}</b> <s>₹{p.mrp:,}</s> <b>· {p.discount_pct}% OFF</b>"
    else:
        price_line = f"<b>🏷️ ₹{p.current_price:,}</b>"
    if p.all_time_low and p.current_price > 0 and p.current_price <= p.all_time_low:
        price_line += "\n<b>🏆 ALL-TIME LOW PRICE!</b>"
    al_col = getattr(p, "color", "") or ""
    al_col_line = f"<b>🎨 {html.escape(al_col)}</b>\n" if al_col else ""

    sep = "─" * 24
    sp_val = f"₹{bill['selling_price']:,}"
    rec_rows = [
        f"<b>🧾 {pm['badge']} ORDER BILL</b>",
        f"<b><code>{sep}</code></b>",
        f"<b><code>{html.escape(_receipt_line('Selling Price', sp_val, 24))}</code></b>",
    ]
    if bill["best_coupon_code"] and bill["best_coupon_savings"] > 0:
        c_lbl = f"Coupon ({bill['best_coupon_code'][:11]})"
        c_val = f"-₹{bill['best_coupon_savings']:,}"
        rec_rows.append(f"<b><code>{html.escape(_receipt_line(c_lbl, c_val, 24))}</code></b>")
    deliv_val = "FREE" if bill["delivery_fee"] == 0 else f"₹{bill['delivery_fee']}"
    rec_rows.append(f"<b><code>{html.escape(_receipt_line('Delivery Fee', deliv_val, 24))}</code></b>")
    if bill["platform_fee"] > 0:
        pf_val = f"₹{bill['platform_fee']}"
        rec_rows.append(f"<b><code>{html.escape(_receipt_line('Platform Fee', pf_val, 24))}</code></b>")
    fp_val = f"₹{bill['final_payable']:,}"
    rec_rows.extend([
        f"<b><code>{sep}</code></b>",
        f"<b><code>{html.escape(_receipt_line('FINAL PAYABLE', fp_val, 24))}</code></b>",
    ])
    receipt_block = "<blockquote>" + "\n".join(rec_rows) + "</blockquote>"

    checked_ist = datetime.now(IST).strftime("%I:%M %p IST")
    mins = al.check_interval_min or 5
    title_clean = _clean_display_title(p.brand, p.title, max_len=65)
    cap = (
        f"<b>🚨 {badge_line}</b>\n\n"
        f"<b>{pm['icon']} {html.escape(p.brand.upper())} · {html.escape(pm['name'])}</b>\n"
        f"<b>{html.escape(title_clean)}</b>\n\n"
        f"{al_col_line}"
        f"{price_line}\n\n"
        f"{size_line}\n\n"
        f"{receipt_block}\n\n"
        f"<b>⏱️ {checked_ist} · 🔔 Alert #{al.id} ({mins}m)</b>"
    )
    return cap[:1020]

def alert_notification_keyboard(p: Product, al: Alert, coupon_code: str = "") -> InlineKeyboardMarkup:
    eff_plat = getattr(p, "platform", "") or detect_platform(getattr(p, "url", "")) or "ajio"
    pm = get_platform_meta(eff_plat)
    lid = _logo_id(eff_plat)
    coupons = json.loads(getattr(p, "coupons_json", "[]") or "[]")
    buy_url = _wrap_affiliate_url(p.url, eff_plat)
    rows = [
        [styled_btn(f"Buy on {pm['name']} Now" if lid else f"🛒 Buy on {pm['name']} Now", url=buy_url, style="success", icon_custom_emoji_id=lid)],
    ]
    hist_url = _build_history_url(p.id)
    if coupons:
        _has_bank = any(c.get("is_bank_offer") for c in coupons)
        if _has_bank or eff_plat in ("flipkart", "amazon"):
            c_lbl = f"💳 Bank & Offers ({len(coupons)})" if len(coupons) > 1 else "💳 View Bank Offer"
        else:
            c_lbl = f"🎟️ Coupons ({len(coupons)})" if len(coupons) > 1 else "🎟️ View Coupon"
        rows.append([
            styled_btn(c_lbl, callback_data=f"bill:{p.id}", style="primary"),
            styled_btn("📊 Analytics", callback_data=f"p_stats:{p.id}:{al.id}", style="primary"),
        ])
    else:
        rows.append([
            styled_btn("📊 Analytics", callback_data=f"p_stats:{p.id}:{al.id}", style="primary"),
            styled_btn("⚙️ Edit Alert", callback_data=f"al_mg:{al.id}", style="primary"),
        ])
    row_mid = []
    if hist_url:
        row_mid.append(styled_btn("📈 Price History", web_app_url=hist_url, style="primary"))
    if coupons:
        row_mid.append(styled_btn("⚙️ Edit Alert", callback_data=f"al_mg:{al.id}", style="primary"))
    if row_mid:
        rows.append(row_mid)
    rows.append([
        styled_btn("🔕 Snooze 6h", callback_data=f"al_snooze:{al.id}", style="primary"),
        styled_btn("⏸️ Pause Alert", callback_data=f"al_pause:{al.id}", style="danger"),
    ])
    return InlineKeyboardMarkup(rows)


def _render_single_alert_manager_bundle(a: Alert) -> Tuple[str, str, InlineKeyboardMarkup]:
    """Scrape-style Product + Alert Manager caption (<= 1020 chars so it renders directly on the Product Photo!)."""
    p = a.product
    eff_plat = (getattr(p, "platform", "") or detect_platform(getattr(p, "url", "")) or "ajio") if p else "ajio"
    pm = get_platform_meta(eff_plat)
    status = "🟢 Active" if a.is_active else "⏸ Paused"
    mins = a.check_interval_min or 5
    cpn_new = bool(getattr(a, "coupon_alert", False) or (a.alert_type or "").lower() == "coupon" or (a.target_price == -1))
    cpn_rem = bool(getattr(a, "coupon_remove_alert", False))
    if cpn_new and cpn_rem:
        cpn_lbl = "🟢 New + Removed"
    elif cpn_new:
        cpn_lbl = "🟢 New / Extra Off"
    elif cpn_rem:
        cpn_lbl = "🟠 On Removed"
    else:
        cpn_lbl = "⚪ OFF"

    prod_lines: List[str] = []
    if p:
        title_clean = _clean_display_title(p.brand, p.title, max_len=56)
        prod_lines.append(f"<b>{pm['icon']} {html.escape((p.brand or pm['name']).upper())} · {html.escape(pm['name'])}</b>")
        prod_lines.append(f"<b>{html.escape(title_clean)}</b>")
        col_txt = (getattr(p, "color", "") or "").strip()
        if col_txt:
            prod_lines.append(f"<b>🎨 {html.escape(col_txt[:36])}</b>")

        cur_p = int(p.current_price or 0)
        mrp_p = int(p.mrp or 0)
        disc_p = int(p.discount_pct or 0)
        try:
            sz_arr = json.loads(p.sizes_json or "[]")
        except Exception:
            sz_arr = []
        in_stk = [str(s.get("size") or "").strip() for s in sz_arr if s.get("in_stock") and str(s.get("size") or "").strip()]
        oos_stk = [str(s.get("size") or "").strip() for s in sz_arr if not s.get("in_stock") and str(s.get("size") or "").strip()]

        if cur_p > 0:
            if not in_stk and oos_stk:
                prod_lines.append(f"<b>🏷️ ₹{cur_p:,} · ⛔ Out of Stock</b>")
            elif mrp_p > cur_p:
                prod_lines.append(f"<b>🏷️ ₹{cur_p:,}</b> <s>₹{mrp_p:,}</s> <b>· {disc_p}% OFF</b>")
            else:
                prod_lines.append(f"<b>🏷️ ₹{cur_p:,}</b>")

        if in_stk:
            prod_lines.append(f"<b>📦 Sizes: {html.escape(' · '.join(in_stk[:8]))}</b>")
        elif oos_stk:
            prod_lines.append("<b>⛔ All Sizes Out of Stock</b>")

        b_code = (getattr(p, "best_coupon_code", "") or "").strip().upper()
        b_sav = int(getattr(p, "best_coupon_savings", 0) or 0)
        f_pay = int(getattr(p, "final_payable", 0) or 0)
        if b_code and b_sav > 0 and f_pay > 0:
            prod_lines.append(f"<b>🎟️ {html.escape(b_code)} (-₹{b_sav:,}) → Pay ₹{f_pay:,}</b>")
        elif f_pay > 0 and f_pay != cur_p:
            prod_lines.append(f"<b>🧾 Final Payable: ₹{f_pay:,}</b>")
    else:
        prod_lines.append(f"<b>📦 Product #{a.product_id}</b>")

    rules_block = (
        f"<blockquote><b>⚙️ ALERT RULES</b>\n"
        f"• Price: <b>{html.escape(_fmt_price_cond(a.target_price))}</b>\n"
        f"• Size: <b>{html.escape(_fmt_size_cond(a.target_size))}</b>\n"
        f"• Coupons: <b>{cpn_lbl}</b>\n"
        f"• Check: <b>Every {mins} min</b></blockquote>"
    )
    fb = (
        f"<b>🔔 ALERT #{a.id}  ·  {status}</b>\n\n"
        + "\n".join(prod_lines)
        + f"\n\n{rules_block}"
    )[:1020]
    rich = ""
    buy_url = _wrap_affiliate_url(p.url, eff_plat) if (p and p.url) else ""
    kb = InlineKeyboardMarkup(
        [r for r in [
            [styled_btn("📦 View Product", callback_data=f"open:{a.product_id}", style="primary"),
             styled_btn("📊 Track Analytics", callback_data=f"p_stats:{a.product_id}:{a.id}", style="success")],
            [styled_btn("💰 Edit Price", callback_data=f"al_mg_p:{a.id}", style="primary"),
             styled_btn("📏 Edit Sizes", callback_data=f"al_mg_s:{a.id}", style="primary")],
            [styled_btn("🎟️ Coupon Alerts", callback_data=f"al_cmenu:{a.id}", style="success" if (cpn_new or cpn_rem) else "primary"),
             styled_btn("⏱️ Edit Interval", callback_data=f"al_mg_t:{a.id}", style="primary")],
            ([styled_btn(f"🛒 Open on {pm['name']}", url=buy_url, style="success")] if buy_url else []),
            [styled_btn("⏸ Pause" if a.is_active else "▶ Resume", callback_data=f"al_tog:{a.id}", style="danger" if a.is_active else "success"),
             styled_btn("🗑️ Delete", callback_data=f"del_al:{a.id}", style="danger")],
            [styled_btn("← Alerts", callback_data="menu:alerts", style="primary"),
             styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
        ] if r]
    )
    return rich, fb, kb


async def _show_alert_manager_card(
    bot,
    chat_id: int,
    msg,
    al: Alert,
    prefix_html: str = "",
) -> None:
    """Shows the Alert Manager card WITH the product photo (scrape-style) — never overwrites live alert notifications."""
    rich_h, fb_h, kb = _render_single_alert_manager_bundle(al)
    cap = (f"{prefix_html}\n\n{fb_h}" if prefix_html else fb_h)[:1020]
    p = al.product
    eff_plat = (getattr(p, "platform", "") or detect_platform(getattr(p, "url", "")) or "ajio") if p else "ajio"
    img_u = (_upgrade_ajio_image_hd(p.image_url or "") if eff_plat == "ajio" else (p.image_url or "")) if p else ""

    # If current message already shows a photo (and is NOT a protected live alert notification), edit caption in place!
    if msg is not None and not _is_alert_notif_msg(msg) and getattr(msg, "photo", None):
        await _edit_card(msg, cap, kb)
        return

    # Otherwise send fresh Product Photo card with scrape-style caption (and clean stale non-alert UI menus)
    if img_u.startswith("http"):
        _cleanup_ui_bg(bot, chat_id)
        try:
            sent = await bot.send_photo(
                chat_id=chat_id,
                photo=img_u,
                caption=cap,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            _track_ui_msg(chat_id, sent.message_id)
            return
        except Exception as exc:
            logger.debug("Alert manager send_photo failed, falling back to text: %s", exc)
    await _navigate_rich(bot, chat_id, msg, rich_h, cap, kb)


def _render_coupon_alert_menu_bundle(a: Alert) -> Tuple[str, str, InlineKeyboardMarkup]:
    """Dedicated Coupon Alert Settings menu for an Alert (New/Better Coupon + Coupon Removed)."""
    p = a.product
    pname = f"{p.brand} — {p.title[:42]}" if p else f"Product #{a.product_id}"
    cpn_new = bool(getattr(a, "coupon_alert", False) or (a.alert_type or "").lower() == "coupon" or (a.target_price == -1))
    cpn_rem = bool(getattr(a, "coupon_remove_alert", False))
    cur_c = (getattr(p, "best_coupon_code", "") or "").strip().upper() if p else ""
    cur_s = int(getattr(p, "best_coupon_savings", 0) or 0) if p else 0
    live_cpn = f"{cur_c} (-₹{cur_s:,})" if (cur_c and cur_s > 0) else "No active coupon"
    all_on = cpn_new and cpn_rem

    rich = (
        f"<p><b>🎟️ COUPON ALERT SETTINGS · #{a.id}</b></p>"
        f"<p><b>{html.escape(pname)}</b></p>"
        f"<table>"
        f"<tr><th><b>Rule</b></th><th><b>Status</b></th></tr>"
        f"<tr><td><b>Live Coupon</b></td><td><b>{html.escape(live_cpn)}</b></td></tr>"
        f"<tr><td><b>🆕 New / Higher Coupon</b></td><td><b>{'🟢 ON' if cpn_new else '⚪ OFF'}</b></td></tr>"
        f"<tr><td><b>❌ Coupon Removed</b></td><td><b>{'🟢 ON' if cpn_rem else '⚪ OFF'}</b></td></tr>"
        f"</table>"
        f"<p><b>Get instant product-card alerts with discount &amp; sizes whenever a coupon arrives, improves, or gets removed.</b></p>"
    )
    fb = (
        f"<b>🎟️ COUPON ALERT SETTINGS · #{a.id}</b>\n"
        f"<b>{html.escape(pname)}</b>\n\n"
        f"<blockquote><b>"
        f"Live Coupon: {html.escape(live_cpn)}\n"
        f"🆕 New / Higher Coupon: {'🟢 ON' if cpn_new else '⚪ OFF'}\n"
        f"❌ Coupon Removed: {'🟢 ON' if cpn_rem else '⚪ OFF'}"
        f"</b></blockquote>"
    )
    kb = InlineKeyboardMarkup([
        [styled_btn("🆕 New / Higher Coupon: ON" if cpn_new else "🆕 New / Higher Coupon: OFF", callback_data=f"al_cnew:{a.id}", style="success" if cpn_new else "primary")],
        [styled_btn("❌ Coupon Removed Alert: ON" if cpn_rem else "❌ Coupon Removed Alert: OFF", callback_data=f"al_crem:{a.id}", style="success" if cpn_rem else "primary")],
        [styled_btn("🔇 Turn Off All" if all_on else "⚡ Enable All Coupon Alerts", callback_data=f"al_call:{a.id}", style="danger" if all_on else "success")],
        [styled_btn("← Back to Alert", callback_data=f"al_mg:{a.id}", style="primary"),
         styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
    ])
    return rich, fb, kb


def _fmt_dur_hm(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    if s < 60:
        return f"{s}s" if s > 0 else "<1m"
    mins = s // 60
    hrs, rem_m = divmod(mins, 60)
    days, rem_h = divmod(hrs, 24)
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if rem_h > 0:
        parts.append(f"{rem_h}h")
    if rem_m > 0 and days == 0:
        parts.append(f"{rem_m}m")
    return " ".join(parts) or "<1m"


def _collect_product_analytics_data(db, product_id: int, alert_id: int = 0, scope: str = "auto") -> Optional[Dict[str, Any]]:
    """Shared analytics engine used by both Summary Analytics and Detail Analytics."""
    p = db.query(Product).filter(Product.id == product_id).first()
    if not p:
        return None

    now = datetime.now(timezone.utc)
    pm = get_platform_meta(getattr(p, "platform", "") or "ajio")
    al_obj = db.query(Alert).filter(Alert.id == alert_id).first() if alert_id > 0 else None

    def _aware(dt):
        if dt is None:
            return now
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    now_ist = now.astimezone(IST)

    def _ist_hm(dt) -> str:
        d_ist = dt.astimezone(IST)
        hm = d_ist.strftime("%I:%M %p").lstrip("0")
        if d_ist.date() == now_ist.date():
            return hm
        return f"{d_ist.strftime('%d %b')} {hm}"

    def _ist_date_hm(dt) -> str:
        d_ist = dt.astimezone(IST)
        hm = d_ist.strftime("%I:%M %p").lstrip("0")
        if d_ist.date() == now_ist.date():
            return f"Today {hm} IST"
        return f"{d_ist.strftime('%d %b')}, {hm} IST"

    def _exact_dur(secs: float) -> str:
        s = max(0, int(round(secs)))
        if s < 60:
            return f"{s}s"
        mins = s // 60
        hrs, rem_m = divmod(mins, 60)
        days, rem_h = divmod(hrs, 24)
        if days > 0:
            if rem_h:
                return f"{days}d {rem_h}h"
            return f"{days}d {rem_m}m" if rem_m else f"{days}d"
        if hrs > 0:
            return f"{hrs}h {rem_m}m" if rem_m else f"{hrs}h"
        return f"{rem_m}m"

    # Decide scope: when opened from an alert, default to "alert" (fresh since alert created!)
    use_alert_scope = (al_obj is not None) and (scope != "all")
    since_dt = _aware(al_obj.created_at) if use_alert_scope else None

    # Check if user tapped "🧹 Clear" to reset analytics baseline to a fresh moment (without deleting chart history!)
    reset_key = f"stats_reset:a:{alert_id}" if use_alert_scope else f"stats_reset:p:{p.id}"
    reset_dt = None
    try:
        raw_rst = (get_setting_str(db, reset_key, "") or "").strip()
        if raw_rst:
            reset_dt = datetime.fromtimestamp(float(raw_rst), tz=timezone.utc)
    except Exception:
        reset_dt = None

    cutoff_dt = None
    is_cleared_baseline = False
    if since_dt is not None and reset_dt is not None:
        cutoff_dt = max(since_dt, reset_dt)
        is_cleared_baseline = reset_dt >= since_dt
    elif reset_dt is not None:
        cutoff_dt = reset_dt
        is_cleared_baseline = True
    elif since_dt is not None:
        cutoff_dt = since_dt

    all_snaps = (
        db.query(PriceSnapshot)
        .filter(PriceSnapshot.product_id == p.id)
        .order_by(PriceSnapshot.recorded_at.asc())
        .all()
    )
    if cutoff_dt is not None:
        slack = timedelta(seconds=0) if is_cleared_baseline else timedelta(seconds=15)
        snaps = [s for s in all_snaps if _aware(s.recorded_at) >= (cutoff_dt - slack)]
        started_dt = cutoff_dt
    else:
        snaps = all_snaps
        started_dt = _aware(snaps[0].recorded_at) if snaps else _aware(p.created_at)

    last_snap_dt = _aware(snaps[-1].recorded_at) if snaps else _aware(getattr(p, "last_checked_at", None) or started_dt)
    tracked_sec = max(0.0, (now - started_dt).total_seconds())
    started_str = _ist_date_hm(started_dt) + (" (Cleared)" if is_cleared_baseline else "")
    last_chk_str = f"{_ist_hm(last_snap_dt)} IST" if snaps else "Waiting for next check..."

    has_active_alert = (
        (al_obj is not None and bool(al_obj.is_active))
        or (
            db.query(Alert)
            .filter(Alert.product_id == p.id, Alert.is_active == True)
            .first()
            is not None
        )
    )
    tail_end_dt = now if (has_active_alert or (now - last_snap_dt).total_seconds() <= 1800) else last_snap_dt

    # Credits & checks from ActivityLog matching this product (filtered by cutoff_dt)
    title_key = (p.title or "")[:36].strip()
    url_key = (p.url or "").split("?")[0].strip()
    log_q = db.query(ActivityLog).filter(
        ActivityLog.event_type.in_(("TRACK", "AUTO_CHECK", "REFRESH", "COLOR_SWITCH", "EXP_TRACK"))
    )
    if cutoff_dt is not None:
        _lg_slack = timedelta(seconds=0) if is_cleared_baseline else timedelta(seconds=15)
        log_q = log_q.filter(ActivityLog.created_at >= (cutoff_dt - _lg_slack))
    matched_logs = []
    for lg in log_q.order_by(ActivityLog.id.desc()).limit(1000).all():
        lu = (lg.site_url or "").split("?")[0].strip()
        lt = (lg.product_title or "").strip()
        if (url_key and lu and (url_key == lu or (p.sku and p.sku.split("_")[-1] in lu))) or (
            title_key and len(title_key) >= 10 and title_key.lower() in lt.lower()
        ):
            matched_logs.append(lg)

    total_checks = max(len(snaps), len(matched_logs))
    total_credits = sum(int(lg.credits_used or 0) for lg in matched_logs)

    def _has_stock_snap(snap) -> bool:
        try:
            arr = json.loads(getattr(snap, "in_stock_sizes", "[]") or "[]")
            return isinstance(arr, list) and len(arr) > 0
        except Exception:
            return False

    # --- PRICE MOVEMENT (Strictly IN-STOCK only — ignores fake OOS MRP spikes!) ---
    in_stock_snaps = [s for s in snaps if int(s.selling_price or 0) > 0 and _has_stock_snap(s)]
    oos_snap_cnt = sum(1 for s in snaps if not _has_stock_snap(s))
    valid_snaps = [(s, int(s.selling_price or 0), _aware(s.recorded_at)) for s in in_stock_snaps]
    cur_p = int(p.current_price or 0)
    if valid_snaps:
        min_p = min(x[1] for x in valid_snaps)
        max_p = max(x[1] for x in valid_snaps)
        last_instock_p = valid_snaps[-1][1]
    else:
        min_p = cur_p
        max_p = cur_p
        last_instock_p = cur_p

    price_runs = []  # [price, start_dt, end_dt, prev_price]
    for _s, sp, ts in valid_snaps:
        if not price_runs:
            price_runs.append([sp, ts, tail_end_dt, None])
        elif price_runs[-1][0] != sp:
            price_runs[-1][2] = ts
            price_runs.append([sp, ts, tail_end_dt, price_runs[-1][0]])

    drops_cnt = 0
    hikes_cnt = 0
    flicks = []  # (new_p, diff, start_dt, end_dt, dur_sec, is_live)
    for idx_r, (rp, r_start, r_end, prev_rp) in enumerate(price_runs):
        dur_r = max(0.0, (r_end - r_start).total_seconds())
        if prev_rp is not None:
            diff_r = rp - prev_rp
            if diff_r < 0:
                drops_cnt += 1
            elif diff_r > 0:
                hikes_cnt += 1
            flicks.append((rp, diff_r, r_start, r_end, dur_r, idx_r == len(price_runs) - 1))

    # --- COUPON HISTORY (Also IN-STOCK only so OOS never logs fake "Coupon Removed @ MRP") ---
    cpn_runs = []  # [code, savings, sp, fp, start_dt, end_dt]
    for s in (in_stock_snaps if in_stock_snaps else []):
        ts = _aware(s.recorded_at)
        c_code = (getattr(s, "best_coupon_code", "") or "").strip().upper()
        sp_v = int(s.selling_price or 0)
        fp_v = int(s.final_payable or 0)
        c_sav = int(getattr(s, "best_coupon_savings", 0) or 0)
        if c_code and c_sav <= 0 and sp_v > 0 and fp_v > 0 and sp_v > fp_v:
            _diff_fb = sp_v - fp_v
            c_sav = _diff_fb if _diff_fb <= int(sp_v * 0.45) else 0
        if not c_code:
            c_sav = 0
        if not cpn_runs:
            cpn_runs.append([c_code, c_sav, sp_v, fp_v, ts, tail_end_dt])
        elif cpn_runs[-1][0] != c_code or (c_code and cpn_runs[-1][1] != c_sav):
            cpn_runs[-1][5] = ts
            cpn_runs.append([c_code, c_sav, sp_v, fp_v, ts, tail_end_dt])

    # --- PER-SIZE STOCK, INTERVALS & CHRONOLOGICAL RESTOCK/REMOVED EVENTS ---
    sz_total_sec: Dict[str, float] = {}
    sz_restocks: Dict[str, int] = {}
    sz_removals: Dict[str, int] = {}
    sz_last_in_dt: Dict[str, datetime] = {}
    sz_live: Dict[str, bool] = {}
    sz_intervals: Dict[str, List[Dict[str, Any]]] = {}  # sz -> list of {start, end, dur, is_live, is_initial}
    open_sz_win: Dict[str, Dict[str, Any]] = {}
    open_sz_in_event: Dict[str, Dict[str, Any]] = {}
    size_events: List[Dict[str, Any]] = []  # chronological IN (restock) & OUT (removed) events
    prev_sz_set = None

    for idx_s, s in enumerate(snaps):
        ts = _aware(s.recorded_at)
        next_ts = _aware(snaps[idx_s + 1].recorded_at) if idx_s + 1 < len(snaps) else tail_end_dt
        seg_sec = max(0.0, (next_ts - ts).total_seconds())
        try:
            cur_sz_set = {str(x).strip() for x in json.loads(s.in_stock_sizes or "[]") if str(x).strip()}
        except Exception:
            cur_sz_set = set()

        for sz_n in sorted(cur_sz_set):
            sz_total_sec[sz_n] = sz_total_sec.get(sz_n, 0.0) + seg_sec
            if prev_sz_set is None:
                sz_last_in_dt.setdefault(sz_n, ts)
                win = {"start": ts, "end": tail_end_dt, "dur": 0.0, "is_live": True, "is_initial": True}
                sz_intervals.setdefault(sz_n, []).append(win)
                open_sz_win[sz_n] = win
            elif sz_n not in prev_sz_set:
                sz_restocks[sz_n] = sz_restocks.get(sz_n, 0) + 1
                sz_last_in_dt[sz_n] = ts
                win = {"start": ts, "end": tail_end_dt, "dur": 0.0, "is_live": True, "is_initial": False}
                sz_intervals.setdefault(sz_n, []).append(win)
                open_sz_win[sz_n] = win
                ev_in = {
                    "type": "IN",
                    "size": sz_n,
                    "time": ts,
                    "end": tail_end_dt,
                    "dur": 0.0,
                    "is_live": True,
                }
                size_events.append(ev_in)
                open_sz_in_event[sz_n] = ev_in

        if prev_sz_set is not None:
            for sz_out in sorted(prev_sz_set - cur_sz_set):
                sz_removals[sz_out] = sz_removals.get(sz_out, 0) + 1
                win = open_sz_win.pop(sz_out, None)
                stayed_sec = 0.0
                was_initial = False
                if win is not None:
                    win["end"] = ts
                    win["is_live"] = False
                    stayed_sec = max(0.0, (ts - win["start"]).total_seconds())
                    win["dur"] = stayed_sec
                    was_initial = bool(win.get("is_initial"))
                ev_in = open_sz_in_event.pop(sz_out, None)
                if ev_in is not None:
                    ev_in["end"] = ts
                    ev_in["is_live"] = False
                    ev_in["dur"] = max(0.0, (ts - ev_in["time"]).total_seconds())
                size_events.append({
                    "type": "OUT",
                    "size": sz_out,
                    "time": ts,
                    "stayed_sec": stayed_sec,
                    "was_initial": was_initial,
                })

        if idx_s == len(snaps) - 1:
            for sz_n in set(sz_total_sec.keys()) | cur_sz_set:
                sz_live[sz_n] = (sz_n in cur_sz_set)
        prev_sz_set = cur_sz_set

    # Finalize any still-open in-stock windows & IN events
    for sz_n, win in open_sz_win.items():
        win["end"] = tail_end_dt
        win["is_live"] = True
        win["dur"] = max(0.0, (tail_end_dt - win["start"]).total_seconds())
    for sz_n, ev_in in open_sz_in_event.items():
        ev_in["end"] = tail_end_dt
        ev_in["is_live"] = True
        ev_in["dur"] = max(0.0, (tail_end_dt - ev_in["time"]).total_seconds())

    cur_live_sizes = []
    cur_oos_sizes = []
    try:
        for x in json.loads(p.sizes_json or "[]"):
            sn = str(x.get("size") or "").strip()
            if not sn:
                continue
            if x.get("in_stock"):
                cur_live_sizes.append(sn)
            else:
                cur_oos_sizes.append(sn)
    except Exception:
        pass

    target_sizes_set = set()
    if al_obj and al_obj.target_size and str(al_obj.target_size).strip().upper() not in ("", "ALL", "ANY"):
        for tok in str(al_obj.target_size).split(","):
            t = tok.strip().upper()
            if t:
                target_sizes_set.add(t)

    raw_title = _clean_display_title(p.brand, p.title, max_len=46)
    pname = f"{(p.brand or pm['name']).upper()} · {raw_title}" if (p.brand and p.brand.lower() not in raw_title.lower()) else raw_title
    scope_badge = f"🔔 Alert #{alert_id}" if use_alert_scope else "📅 All-Time"
    cur_scope_arg = "alert" if use_alert_scope else "all"
    refreshed_ist = now_ist.strftime("%I:%M:%S %p IST").lstrip("0")

    return {
        "p": p,
        "pm": pm,
        "al_obj": al_obj,
        "alert_id": alert_id,
        "use_alert_scope": use_alert_scope,
        "cur_scope_arg": cur_scope_arg,
        "scope_badge": scope_badge,
        "pname": pname,
        "refreshed_ist": refreshed_ist,
        "now": now,
        "now_ist": now_ist,
        "tail_end_dt": tail_end_dt,
        "is_cleared_baseline": is_cleared_baseline,
        "snaps": snaps,
        "in_stock_snaps": in_stock_snaps,
        "valid_snaps": valid_snaps,
        "oos_snap_cnt": oos_snap_cnt,
        "started_str": started_str,
        "last_chk_str": last_chk_str,
        "tracked_sec": tracked_sec,
        "total_checks": total_checks,
        "total_credits": total_credits,
        "cur_p": cur_p,
        "min_p": min_p,
        "max_p": max_p,
        "last_instock_p": last_instock_p,
        "price_runs": price_runs,
        "drops_cnt": drops_cnt,
        "hikes_cnt": hikes_cnt,
        "flicks": flicks,
        "cpn_runs": cpn_runs,
        "sz_total_sec": sz_total_sec,
        "sz_restocks": sz_restocks,
        "sz_removals": sz_removals,
        "sz_live": sz_live,
        "sz_intervals": sz_intervals,
        "size_events": size_events,
        "cur_live_sizes": cur_live_sizes,
        "cur_oos_sizes": cur_oos_sizes,
        "target_sizes_set": target_sizes_set,
        "_ist_hm": _ist_hm,
        "_ist_date_hm": _ist_date_hm,
        "_exact_dur": _exact_dur,
    }


def _render_product_analytics_bundle(db, product_id: int, alert_id: int = 0, scope: str = "auto") -> Tuple[str, str, InlineKeyboardMarkup]:
    """Clean bold vertical timeline Product/Alert Analytics with full Size Stock & Coupon durations."""
    d = _collect_product_analytics_data(db, product_id, alert_id=alert_id, scope=scope)
    if not d:
        kb_nf = InlineKeyboardMarkup([[styled_btn("🏠 Home", callback_data="menu:home", style="primary")]])
        return "", "<b>⚠️ Product not found.</b>", kb_nf

    p = d["p"]
    pm = d["pm"]
    al_obj = d["al_obj"]
    use_alert_scope = d["use_alert_scope"]
    cur_scope_arg = d["cur_scope_arg"]
    _exact_dur = d["_exact_dur"]
    now_ist = d["now_ist"]
    today_date = now_ist.date()

    def _fmt_dt_dot(dt_val: Optional[datetime]) -> str:
        if not dt_val:
            return "—"
        if dt_val.tzinfo is None:
            dt_val = dt_val.replace(tzinfo=timezone.utc)
        ist_d = dt_val.astimezone(IST)
        hm = ist_d.strftime("%I:%M %p").lstrip("0")
        if ist_d.date() == today_date:
            return f"Today · {hm}"
        return f"{ist_d.strftime('%d %b').lstrip('0')} · {hm}"

    upd_str = f"{now_ist.strftime('%d %b').lstrip('0')} · {now_ist.strftime('%I:%M %p').lstrip('0')}"

    if d["snaps"]:
        start_dt = d["snaps"][0].recorded_at
        last_dt = d["snaps"][-1].recorded_at
    else:
        start_dt = getattr(al_obj, "created_at", None) if use_alert_scope and al_obj else getattr(p, "created_at", None)
        last_dt = getattr(p, "last_checked_at", None) or start_dt
    started_dot = _fmt_dt_dot(start_dt)
    last_dot = _fmt_dt_dot(last_dt)

    interval_m = int(getattr(al_obj, "check_interval_min", 0) or 0) if al_obj else _get_interval_minutes(db)
    if interval_m <= 0:
        interval_m = _get_interval_minutes(db)

    is_live_now = bool(d["cur_live_sizes"])
    avg_p = int(getattr(p, "avg_price", 0) or 0)
    if not avg_p and d["valid_snaps"]:
        avg_p = int(round(sum(x[1] for x in d["valid_snaps"]) / len(d["valid_snaps"])))
    score, verdict = _compute_deal_score(
        d["cur_p"],
        int(getattr(p, "mrp", 0) or 0),
        avg_p,
        d["min_p"],
        pre_sale_hike=bool(getattr(p, "pre_sale_hike", False)),
        is_oos=(not is_live_now),
    )

    short_name = _short_log_product(f"{p.brand or ''} — {p.title or ''}", max_len=34) or d["pname"]

    lines: List[str] = [
        f"{_sans_bold('ANALYTICS')} ✦ {d['scope_badge']}",
        f"{pm['icon']} {html.escape(short_name)}",
        f"🕑 Updated {upd_str}",
        "",
        f"🚀 {started_dot} ━ Started" + (" (Cleared)" if d["is_cleared_baseline"] else ""),
        " ┊",
        f" ┊ ⏳ {_exact_dur(d['tracked_sec'])} tracked",
        f" ┊ 🔎 {d['total_checks']:,} checks · 💸 {d['total_credits']:,} cr",
        f" ┊ 🔁 Every {interval_m} min",
        " ┊",
        f"🕑 {last_dot} ━ Last check",
    ]

    if is_live_now:
        v_short = verdict.split("·")[0].strip() if verdict else ""
        v_tail = f" · {v_short}" if v_short else ""
        lines.append(f" ┊ 🟢 In Stock · ₹{d['cur_p']:,}{v_tail}")
    else:
        lines.append(" ┊ ⛔ Out of Stock")
    lines.append(" ┊")

    # 📦 SIZES — show live/OOS + per-size restock & duration snapshot!
    lines.append(f"📦 {_sans_bold('SIZES')}")
    if d["target_sizes_set"]:
        lines.append(f" ┊ 🎯 Watching: {html.escape(', '.join(sorted(d['target_sizes_set'])))}")
    if d["cur_live_sizes"]:
        lines.append(f" ┊ 🟢 Live: {html.escape(' · '.join(d['cur_live_sizes'][:10]))}")
    if d["cur_oos_sizes"]:
        lines.append(f" ┊ ⛔ OOS: {html.escape(' · '.join(d['cur_oos_sizes'][:10]))}")
    elif not d["cur_live_sizes"]:
        lines.append(" ┊ ⛔ All Out of Stock")

    # Show quick per-size stock summary for target + recently changed sizes
    all_sz_keys = list(dict.fromkeys(list(d["sz_restocks"].keys()) + list(d["sz_removals"].keys()) + list(d["sz_intervals"].keys())))
    all_sz_keys.sort(key=lambda s: (0 if s.upper() in d["target_sizes_set"] else 1, -d["sz_restocks"].get(s, 0), -d["sz_removals"].get(s, 0), s))
    shown_sz_sum = 0
    for sz_k in all_sz_keys:
        if shown_sz_sum >= 3:
            break
        rc = d["sz_restocks"].get(sz_k, 0)
        rm = d["sz_removals"].get(sz_k, 0)
        wins = d["sz_intervals"].get(sz_k) or []
        if not wins and sz_k.upper() not in d["target_sizes_set"]:
            continue
        ic_sz = "🎯" if sz_k.upper() in d["target_sizes_set"] else "★"
        if d["sz_live"].get(sz_k, False) and wins:
            lw = wins[-1]
            lines.append(f" ┊ {ic_sz} {html.escape(sz_k)}: 🟢 Live {_exact_dur(lw.get('dur', 0))} (since {_fmt_dt_dot(lw['start'])})")
        elif wins:
            lw = wins[-1]
            oos_sec = max(0.0, (d["tail_end_dt"] - lw["end"]).total_seconds())
            lines.append(f" ┊ {ic_sz} {html.escape(sz_k)}: ⛔ OOS {_exact_dur(oos_sec)} · {rc}× in · live {_exact_dur(d['sz_total_sec'].get(sz_k, 0))}")
        else:
            lines.append(f" ┊ {ic_sz} {html.escape(sz_k)}: ⛔ Never in stock yet")
        shown_sz_sum += 1
    lines.append(" ┊")

    # 💰 PRICE
    lines.append(f"💰 {_sans_bold('PRICE')}")
    if d["valid_snaps"]:
        now_txt = f"Now ₹{d['cur_p']:,}" if is_live_now else f"Last ₹{d['last_instock_p']:,}"
        lines.append(f" ┊ {now_txt} · Low ₹{d['min_p']:,} · High ₹{d['max_p']:,}")
        if d["flicks"]:
            lines.append(f" ┊ 📉 {d['drops_cnt']} drops · 📈 {d['hikes_cnt']} hikes" + (f" · Avg ₹{avg_p:,}" if avg_p > 0 else ""))
        elif avg_p > 0:
            lines.append(f" ┊ Avg ₹{avg_p:,} · Steady")
    elif d["is_cleared_baseline"] and not d["snaps"]:
        lines.append(" ┊ 🧹 Freshly reset — tracking from now")
    else:
        lines.append(" ┊ No in-stock data yet")
    if d["oos_snap_cnt"] > 0:
        lines.append(f" ┊ 🛡️ {d['oos_snap_cnt']:,} OOS check{'s' if d['oos_snap_cnt'] != 1 else ''} ignored")
    lines.append(" ┊")

    # 🎟️ COUPON (with duration!)
    lines.append(f"🎟️ {_sans_bold('COUPON')}")
    cur_c_code = (getattr(p, "best_coupon_code", "") or "").strip().upper()
    cur_c_sav = int(getattr(p, "best_coupon_savings", 0) or 0)
    cpn_runs = d["cpn_runs"]
    cpn_lines: List[str] = []
    if cpn_runs:
        last_r = cpn_runs[-1]
        cur_dur = _exact_dur(max(0.0, (last_r[5] - last_r[4]).total_seconds()))
        if last_r[0]:
            cpn_lines.append(f"🟢 {html.escape(last_r[0])} · -₹{last_r[1]:,} · {cur_dur}")
        else:
            cpn_lines.append(f"⚪ None active ({cur_dur})")
        active_runs = [r for r in cpn_runs if r[0]]
        if active_runs:
            best_r = max(active_runs, key=lambda x: (x[1], -x[3] if x[3] > 0 else 0))
            if best_r[0] != last_r[0] or best_r[1] != last_r[1]:
                cpn_lines.append(f"🏆 Best: {html.escape(best_r[0])} · -₹{best_r[1]:,}")
    elif cur_c_code and cur_c_sav > 0:
        cpn_lines.append(f"🟢 {html.escape(cur_c_code)} · -₹{cur_c_sav:,}")
    else:
        cpn_lines.append("⚪ No coupon detected yet")

    for idx_c, cl in enumerate(cpn_lines):
        prefix = " ┗ " if idx_c == len(cpn_lines) - 1 else " ┊ "
        lines.append(prefix + cl)

    fb = "<b>" + "\n".join(lines) + "</b>"
    rich = ""

    hist_url = _build_history_url(p.id)
    back_btn = (
        styled_btn("← Back to Alert", callback_data=f"al_mg:{alert_id}", style="primary")
        if alert_id > 0
        else styled_btn("← Back to Product", callback_data=f"open:{p.id}", style="primary")
    )
    row_det = [styled_btn("📋 Full Timeline & Restock Log", callback_data=f"p_stats_det:{p.id}:{alert_id}:{cur_scope_arg}:all:0", style="success")]
    row_top = [styled_btn("🔄 Refresh", callback_data=f"p_stats:{p.id}:{alert_id}:{cur_scope_arg}", style="primary")]
    if hist_url:
        row_top.append(styled_btn("📈 Interactive Chart", web_app_url=hist_url, style="primary"))
    row_mid = []
    if al_obj is not None:
        row_mid.append(styled_btn("📅 All-Time" if use_alert_scope else "🔔 Since Alert", callback_data=f"p_stats:{p.id}:{alert_id}:{'all' if use_alert_scope else 'alert'}", style="primary"))
    row_mid.append(styled_btn("🧹 Reset Stats", callback_data=f"p_stats_clr:{p.id}:{alert_id}:{cur_scope_arg}", style="danger"))
    kb_rows = [
        row_det,
        row_top,
        row_mid,
        [back_btn, styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
    ]
    return rich, fb, InlineKeyboardMarkup(kb_rows)


def _render_product_detail_analytics_bundle(
    db,
    product_id: int,
    alert_id: int = 0,
    scope: str = "auto",
    tab: str = "all",
    page: int = 0,
) -> Tuple[str, str, InlineKeyboardMarkup]:
    """Complete Bold Box + Vertical Timeline Detail Analytics: Every size's exact restock/OOS windows & durations."""
    d = _collect_product_analytics_data(db, product_id, alert_id=alert_id, scope=scope)
    if not d:
        kb_nf = InlineKeyboardMarkup([[styled_btn("🏠 Home", callback_data="menu:home", style="primary")]])
        return "", "<b>⚠️ Product not found.</b>", kb_nf

    p = d["p"]
    pm = d["pm"]
    al_obj = d["al_obj"]
    use_alert_scope = d["use_alert_scope"]
    cur_scope_arg = d["cur_scope_arg"]
    _exact_dur = d["_exact_dur"]
    now_ist = d["now_ist"]
    today_date = now_ist.date()

    tab = (tab or "all").lower()
    if tab not in ("all", "sizes", "coupons", "price"):
        tab = "all"
    page = max(0, int(page or 0))

    def _fmt_rel_dot(dt_val: Optional[datetime]) -> str:
        if not dt_val:
            return "—"
        if dt_val.tzinfo is None:
            dt_val = dt_val.replace(tzinfo=timezone.utc)
        ist_d = dt_val.astimezone(IST)
        hm = ist_d.strftime("%I:%M %p").lstrip("0")
        if ist_d.date() == today_date:
            return f"Today · {hm}"
        return f"{ist_d.strftime('%d %b').lstrip('0')} · {hm}"

    def _box(title_txt: str, body_lines: List[str]) -> str:
        return f"┏━ {title_txt}\n" + "\n".join(f"┃{(' ' + ln) if ln else ''}" for ln in body_lines) + "\n┗━━━━━━━━━━━━━━"

    brand_up = (p.brand or pm["name"] or "PRODUCT").strip().upper()
    clean_t = _clean_display_title(p.brand, p.title, max_len=38)
    if brand_up.lower() in clean_t.lower():
        clean_t = re.sub(re.escape(brand_up), "", clean_t, flags=re.I).strip(" -·|") or clean_t

    if d["snaps"]:
        start_dt = d["snaps"][0].recorded_at
    else:
        start_dt = getattr(al_obj, "created_at", None) if use_alert_scope and al_obj else getattr(p, "created_at", None)
    since_dot = _fmt_rel_dot(start_dt)
    upd_dot = _fmt_rel_dot(d["now"])

    size_events_rev = list(reversed(d["size_events"]))
    cpn_runs_rev = [(cr, idx == len(d["cpn_runs"]) - 1) for idx, cr in enumerate(d["cpn_runs"])]
    cpn_runs_rev.reverse()
    price_runs_rev = [(pr, idx == len(d["price_runs"]) - 1) for idx, pr in enumerate(d["price_runs"])]
    price_runs_rev.reverse()

    # Include ALL sizes that were ever in stock, restocked, removed, OR are target sizes
    all_tracked_sz = list(dict.fromkeys(
        list(d["target_sizes_set"])
        + list(d["sz_restocks"].keys())
        + list(d["sz_removals"].keys())
        + list(d["sz_intervals"].keys())
        + list(d["cur_live_sizes"])
    ))

    def _sz_sort_key(sz_n: str):
        return (
            0 if sz_n.upper() in d["target_sizes_set"] else 1,
            0 if d["sz_live"].get(sz_n, False) else 1,
            -d["sz_restocks"].get(sz_n, 0),
            -d["sz_removals"].get(sz_n, 0),
            -d["sz_total_sec"].get(sz_n, 0.0),
            sz_n,
        )

    all_tracked_sz.sort(key=_sz_sort_key)

    def _build_size_card(sizes_to_show: List[str], max_wins: int = 3, extra_sizes: int = 0) -> str:
        lines_s: List[str] = []
        if sizes_to_show:
            for sz_n in sizes_to_show:
                ic_sz = "🎯" if sz_n.upper() in d["target_sizes_set"] else "★"
                rc = d["sz_restocks"].get(sz_n, 0)
                rm = d["sz_removals"].get(sz_n, 0)
                tot_d = _exact_dur(d["sz_total_sec"].get(sz_n, 0.0))
                wins = d["sz_intervals"].get(sz_n) or []
                is_live_sz = d["sz_live"].get(sz_n, False)
                if is_live_sz and wins:
                    cur_live_dur = _exact_dur(wins[-1].get("dur", 0.0))
                    now_st = f"🟢 Live ({cur_live_dur})"
                elif is_live_sz:
                    now_st = "🟢 Live"
                elif wins:
                    oos_dur = _exact_dur(max(0.0, (d["tail_end_dt"] - wins[-1]["end"]).total_seconds()))
                    now_st = f"⛔ OOS ({oos_dur})"
                else:
                    now_st = "⛔ OOS"

                lines_s.append("")
                lines_s.append(f"{ic_sz} {html.escape(sz_n)} · {now_st}")
                lines_s.append(f"🔁 {rc}× in · {rm}× out")
                lines_s.append(f"⏳ Live total ▸ {tot_d}")
                if wins:
                    for w in reversed(wins[-max_wins:]):
                        st_lbl = _fmt_rel_dot(w["start"]) + (" (start)" if w.get("is_initial") else "")
                        en_lbl = "Now" if w.get("is_live") else _fmt_rel_dot(w["end"])
                        dur_lbl = _exact_dur(w.get("dur", 0.0))
                        lines_s.append(f" ↳ {st_lbl}")
                        lines_s.append(f"   → {en_lbl}")
                        lines_s.append(f"   ⏳ {dur_lbl}")
                    if len(wins) > max_wins:
                        lines_s.append(f"   ➕ {len(wins) - max_wins} older window{'s' if len(wins) - max_wins != 1 else ''}")
                else:
                    lines_s.append(" ↳ Never in stock in this period")
            if extra_sizes > 0:
                lines_s.append("")
                lines_s.append(f"➕ {extra_sizes} more size{'s' if extra_sizes != 1 else ''} · tap 📦 Sizes")
        else:
            live_txt = ", ".join(d["cur_live_sizes"][:8]) if d["cur_live_sizes"] else "None"
            lines_s.append("No size stock history recorded yet")
            lines_s.append(f"🟢 Live now ▸ {html.escape(live_txt)}")
        ev_cnt = len(size_events_rev)
        ev_w = "event" if ev_cnt == 1 else "events"
        return _box(f"📦 {_sans_bold('SIZE TIMELINE')} ▸ {ev_cnt} {ev_w}", lines_s)

    def _build_recent_events_card(ev_slice: List[Dict[str, Any]], title_lbl: str, rem_more: int = 0) -> str:
        ev_lines: List[str] = []
        if ev_slice:
            for ev in ev_slice:
                sz = html.escape(ev["size"])
                tm = _fmt_rel_dot(ev["time"])
                if ev["type"] == "IN":
                    dur_s = _exact_dur(ev.get("dur", 0.0))
                    if ev.get("is_live"):
                        ev_lines.append(f"🟢 {tm}")
                        ev_lines.append(f"   {sz} restocked → Now (live {dur_s})")
                    else:
                        en_s = _fmt_rel_dot(ev.get("end"))
                        ev_lines.append(f"🟢 {tm}")
                        ev_lines.append(f"   {sz} restocked → {en_s} ({dur_s})")
                else:
                    stayed_s = _exact_dur(ev.get("stayed_sec", 0.0))
                    ev_lines.append(f"⛔ {tm}")
                    ev_lines.append(f"   {sz} OOS · was live {stayed_s}")
            if rem_more > 0:
                ev_lines.append(f"➕ {rem_more} more · tap 📦 Sizes")
        else:
            ev_lines.append("No size restock/OOS events recorded yet")
        return _box(title_lbl, ev_lines)

    def _build_coupon_timeline_block(runs_slice: List[Tuple[List[Any], bool]], total_cnt: int, pg_tag: str = "") -> str:
        out = [f"🎟️ {_sans_bold('COUPON TIMELINE')} ▸ {total_cnt}{pg_tag}"]
        if not runs_slice:
            out.append(" ┗ ⚪ No coupon history recorded yet")
            return "\n".join(out)
        for idx_c, (cr, is_lat) in enumerate(runs_slice):
            r_code, r_sav, r_sp, r_fp, r_st, r_en = cr
            r_dur = _exact_dur(max(0.0, (r_en - r_st).total_seconds()))
            is_last_item = (idx_c == len(runs_slice) - 1)
            st_s = _fmt_rel_dot(r_st)
            en_s = "Now" if is_lat else _fmt_rel_dot(r_en)
            if r_code:
                dot = "🟢" if is_lat else "🟡"
                now_tag = "  ◀ now" if is_lat else ""
                sav_part = f" · -₹{r_sav:,}" if r_sav > 0 else ""
                pay_part = f" · ₹{r_fp:,}" if r_fp > 0 else ""
                out.append(f" {dot} {html.escape(r_code)}{sav_part}{pay_part}{now_tag}")
                if is_lat:
                    out.append(f" ┊ {st_s} → Now")
                    dur_line = f"⏳ {r_dur} · active"
                else:
                    out.append(f" ┊ {st_s}")
                    out.append(f" ┊    → {en_s}")
                    dur_line = f"⏳ {r_dur} · removed"
            else:
                out.append(f" 🔴 No Coupon · ₹{r_sp:,}" + ("  ◀ now" if is_lat else ""))
                if is_lat:
                    out.append(f" ┊ {st_s} → Now")
                    dur_line = f"⏳ {r_dur} · active"
                else:
                    out.append(f" ┊ {st_s}")
                    out.append(f" ┊    → {en_s}")
                    dur_line = f"⏳ {r_dur} · ended"
            out.append((" ┗ " if is_last_item else " ┊ ") + dur_line)
            if not is_last_item:
                out.append(" ┊")
        return "\n".join(out)

    def _build_price_timeline_card(runs_slice: List[Tuple[List[Any], bool]], total_cnt: int, pg_tag: str = "") -> str:
        pr_lines: List[str] = []
        if runs_slice:
            for pr, is_lat in runs_slice:
                rp, r_st, r_en, prev_rp = pr
                r_dur = _exact_dur(max(0.0, (r_en - r_st).total_seconds()))
                st_s = _fmt_rel_dot(r_st)
                en_s = "Now" if is_lat else _fmt_rel_dot(r_en)
                if prev_rp is None:
                    pr_lines.append(f"🏷️ ₹{rp:,} (start)")
                else:
                    diff_r = rp - prev_rp
                    pct_r = int(round((abs(diff_r) * 100.0) / prev_rp)) if prev_rp > 0 else 0
                    arrow = "📉" if diff_r < 0 else "📈"
                    sign = "-" if diff_r < 0 else "+"
                    pr_lines.append(f"{arrow} ₹{rp:,} ({sign}₹{abs(diff_r):,} / {sign}{pct_r}%)")
                pr_lines.append(f"   {st_s} → {en_s}")
                pr_lines.append(f"   ⏳ {r_dur}")
        else:
            pr_lines.append("No verified in-stock price data yet")
        if d["oos_snap_cnt"] > 0:
            pr_lines.append(f"🛡️ {d['oos_snap_cnt']:,} OOS check{'s' if d['oos_snap_cnt'] != 1 else ''} ignored")
        lvl_w = "level" if total_cnt == 1 else "levels"
        return _box(f"💰 {_sans_bold('PRICE TIMELINE')} ▸ {total_cnt} {lvl_w}{pg_tag}", pr_lines)

    blocks: List[str] = []
    total_pages = 1

    if tab == "all":
        show_sz = all_tracked_sz[:4]
        extra_sz = max(0, len(all_tracked_sz) - len(show_sz))
        blocks.append(_build_size_card(show_sz, max_wins=2, extra_sizes=extra_sz))
        if size_events_rev:
            rem_ev = max(0, len(size_events_rev) - 6)
            blocks.append(_build_recent_events_card(size_events_rev[:6], f"⚡ {_sans_bold('RECENT EVENTS')}", rem_more=rem_ev))
        blocks.append(_build_coupon_timeline_block(cpn_runs_rev[:3], len(cpn_runs_rev)))
        blocks.append(_build_price_timeline_card(price_runs_rev[:3], len(price_runs_rev)))

    elif tab == "sizes":
        per_page = 10
        total_pages = max(1, (len(size_events_rev) + per_page - 1) // per_page)
        page = min(page, total_pages - 1)
        if page == 0:
            blocks.append(_build_size_card(all_tracked_sz[:8], max_wins=4, extra_sizes=max(0, len(all_tracked_sz) - 8)))
        ev_slice = size_events_rev[page * per_page : (page + 1) * per_page]
        pg_lbl = f" · {page + 1}/{total_pages}" if total_pages > 1 else ""
        blocks.append(_build_recent_events_card(ev_slice, f"⚡ {_sans_bold('SIZE EVENTS')} ▸ {len(size_events_rev)}{pg_lbl}"))

    elif tab == "coupons":
        per_page = 6
        total_pages = max(1, (len(cpn_runs_rev) + per_page - 1) // per_page)
        page = min(page, total_pages - 1)
        cpn_slice = cpn_runs_rev[page * per_page : (page + 1) * per_page]
        pg_lbl = f" · {page + 1}/{total_pages}" if total_pages > 1 else ""
        blocks.append(_build_coupon_timeline_block(cpn_slice, len(cpn_runs_rev), pg_tag=pg_lbl))

    elif tab == "price":
        per_page = 8
        total_pages = max(1, (len(price_runs_rev) + per_page - 1) // per_page)
        page = min(page, total_pages - 1)
        pr_slice = price_runs_rev[page * per_page : (page + 1) * per_page]
        pg_lbl = f" · {page + 1}/{total_pages}" if total_pages > 1 else ""
        blocks.append(_build_price_timeline_card(pr_slice, len(price_runs_rev), pg_tag=pg_lbl))

    tab_hdr = {
        "all": _sans_bold("DETAIL ANALYTICS"),
        "sizes": _sans_bold("SIZE ANALYTICS"),
        "coupons": _sans_bold("COUPON ANALYTICS"),
        "price": _sans_bold("PRICE ANALYTICS"),
    }[tab]

    hdr_lines = [
        f"{tab_hdr} ✦ {d['scope_badge']}",
        "",
        f"{pm['icon']} {html.escape(brand_up)}",
        f"{html.escape(clean_t)}",
        "",
        f"🚀 Since {since_dot}",
    ]
    if d["is_cleared_baseline"]:
        hdr_lines.append("🧹 Cleared")
    hdr_lines.append(f"🕑 Updated {upd_dot}")
    header_txt = "\n".join(hdr_lines) + "\n\n\n"

    shown_blocks = list(blocks)
    fb = "<b>" + header_txt + "\n\n\n".join(shown_blocks) + "</b>"
    while len(fb) > 3950 and len(shown_blocks) > 1:
        shown_blocks.pop()
        fb = "<b>" + header_txt + "\n\n\n".join(shown_blocks) + "\n\n➕ Tap tabs below for full history</b>"

    def _tab_btn(key: str, label: str):
        is_cur = (tab == key)
        return styled_btn(
            f"✓ {label}" if is_cur else label,
            callback_data=f"p_stats_det:{p.id}:{alert_id}:{cur_scope_arg}:{key}:0",
            style="success" if is_cur else "primary",
        )

    kb_rows = [
        [_tab_btn("all", "All"), _tab_btn("sizes", "📦 Sizes"), _tab_btn("coupons", "🎟️ Coupons"), _tab_btn("price", "💰 Price")],
    ]
    if total_pages > 1:
        pg_row = []
        if page > 0:
            pg_row.append(styled_btn("◀ Prev", callback_data=f"p_stats_det:{p.id}:{alert_id}:{cur_scope_arg}:{tab}:{page - 1}", style="primary"))
        pg_row.append(styled_btn(f"Page {page + 1}/{total_pages}", callback_data=f"p_stats_det:{p.id}:{alert_id}:{cur_scope_arg}:{tab}:{page}", style="primary"))
        if page + 1 < total_pages:
            pg_row.append(styled_btn("Next ▶", callback_data=f"p_stats_det:{p.id}:{alert_id}:{cur_scope_arg}:{tab}:{page + 1}", style="primary"))
        kb_rows.append(pg_row)

    ctrl_row = [styled_btn("🔄 Refresh", callback_data=f"p_stats_det:{p.id}:{alert_id}:{cur_scope_arg}:{tab}:{page}", style="success")]
    if al_obj is not None:
        ctrl_row.append(
            styled_btn(
                "📅 All-Time" if use_alert_scope else "🔔 Since Alert",
                callback_data=f"p_stats_det:{p.id}:{alert_id}:{'all' if use_alert_scope else 'alert'}:{tab}:0",
                style="primary",
            )
        )
    ctrl_row.append(styled_btn("← Summary", callback_data=f"p_stats:{p.id}:{alert_id}:{cur_scope_arg}", style="primary"))
    kb_rows.append(ctrl_row)

    back_btn = (
        styled_btn("← Back to Alert", callback_data=f"al_mg:{alert_id}", style="primary")
        if alert_id > 0
        else styled_btn("← Back to Product", callback_data=f"open:{p.id}", style="primary")
    )
    kb_rows.append([back_btn, styled_btn("🏠 Home", callback_data="menu:home", style="primary")])

    return "", fb, InlineKeyboardMarkup(kb_rows)


def _render_single_alert_manager(a: Alert) -> Tuple[str, InlineKeyboardMarkup]:
    _, fb, kb = _render_single_alert_manager_bundle(a)
    return fb, kb


# ==================== COMMANDS ====================
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _ensure_access(update, context):
        return
    await update.message.reply_text(
        "<b>❓ HOW TO USE DMRX ALERT</b>\n<blockquote><b>"
        "1. Paste any Ajio, Myntra, Flipkart, or Amazon product link.\n"
        "2. Check live price, colours, sizes &amp; final bill with coupons.\n"
        "3. Tap 🔔 Set Alert for instant 24/7 price drop &amp; restock alerts.\n"
        "4. Commands: /start · /list · /alerts · /cancel · /export_csv</b></blockquote>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Home", callback_data="menu:home", style="primary")]]),
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    PENDING_INPUT.pop(chat_id, None)
    for _pk in [k for k in list(PENDING_SIZE_PICK.keys()) if isinstance(k, tuple) and k[0] == chat_id]:
        PENDING_SIZE_PICK.pop(_pk, None)
    ok = await _ensure_access(chat_id, update.effective_user, context, reply_fn=update.message.reply_text, is_start=True)
    if not ok:
        return
    await _send_home_screen(context.bot, chat_id, clean_prev=True)


async def cmd_setlogo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Usage: /setlogo ajio <custom_emoji>  (or /setlogo amazon <emoji>, flipkart, myntra, or /setlogo clear)"""
    chat_id = update.effective_chat.id
    if not _is_admin(chat_id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    args = context.args or []
    if not args:
        await update.message.reply_text(
            "<b>🎨 SET STORE LOGO (Telegram Custom Emoji)</b>\n"
            "<blockquote><b>"
            "Send: <code>/setlogo ajio &lt;custom_emoji&gt;</code>\n"
            "Stores: <code>ajio</code> · <code>amazon</code> · <code>flipkart</code> · <code>myntra</code>\n"
            "Clear all: <code>/setlogo clear</code>\n\n"
            "Note: Bot owner needs Telegram Premium for custom logos to render on buttons."
            "</b></blockquote>",
            parse_mode=ParseMode.HTML,
        )
        return
    plat = args[0].lower().strip()
    db = SessionLocal()
    try:
        if plat == "clear":
            set_setting(db, "store_logo_emoji_ids", "{}")
            await update.message.reply_text("<b>🧹 All custom store logos cleared.</b>", parse_mode=ParseMode.HTML)
            return
        if plat not in ("ajio", "amazon", "flipkart", "myntra"):
            await update.message.reply_text("<b>❌ Valid stores: <code>ajio</code>, <code>amazon</code>, <code>flipkart</code>, <code>myntra</code></b>", parse_mode=ParseMode.HTML)
            return
        emoji_id = ""
        for ent in (update.message.entities or []):
            if getattr(ent, "type", "") == "custom_emoji" and getattr(ent, "custom_emoji_id", ""):
                emoji_id = str(ent.custom_emoji_id)
                break
        if not emoji_id and len(args) >= 2 and args[1].isdigit():
            emoji_id = args[1]
        if not emoji_id:
            await update.message.reply_text(
                f"<b>❌ No custom emoji found. Send a Telegram custom emoji after <code>/setlogo {plat}</code> (or paste its numeric custom_emoji_id).</b>",
                parse_mode=ParseMode.HTML,
            )
            return
        _save_store_logo(db, plat, emoji_id)
    finally:
        db.close()
    pm = get_platform_meta(plat)
    await update.message.reply_text(
        f"<b>✅ {pm['name']} custom logo saved! (ID: <code>{emoji_id}</code>)</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [styled_btn(pm["name"], callback_data=f"store:{plat}", style="success", icon_custom_emoji_id=emoji_id)],
            [styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
        ]),
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    rich_h, fb_h, kb = _render_status_rich_bundle(update.effective_chat.id)
    await _send_rich_html(context.bot, update.effective_chat.id, rich_h, fb_h, reply_markup=kb)


async def cmd_logs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    rich_h, fb_h, kb = _render_logs_rich_bundle("all", 0)
    await _send_rich_html(context.bot, update.effective_chat.id, rich_h, fb_h, reply_markup=kb)


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    rich_h, fb_h, kb = settings_menu_rich_bundle(update.effective_chat.id)
    await _send_rich_html(context.bot, update.effective_chat.id, rich_h, fb_h, reply_markup=kb)


async def cmd_setkey(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not _is_admin(chat_id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    args = context.args or []
    if not args:
        PENDING_INPUT[chat_id] = {"mode": "scraperapi_add"}
        await update.message.reply_text(
            f"<b>🚀 Paste your ScraperAPI key(s) (one per line · max {MAX_API_KEYS}):</b>",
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


async def cmd_proxies(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    db = SessionLocal()
    try:
        rich_h, fb_h, kb = _render_proxy_manager_bundle(db, 0)
    finally:
        db.close()
    await _send_rich_html(context.bot, update.effective_chat.id, rich_h, fb_h, reply_markup=kb)


async def cmd_credits(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    wait = await update.message.reply_text("<b>🧪 Checking live credits across all API keys...</b>", parse_mode=ParseMode.HTML)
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
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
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
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    args = context.args or []
    if len(args) != 3:
        await update.message.reply_text("<b>Usage: <code>/setfees 49 799 23</code></b>", parse_mode=ParseMode.HTML)
        return
    try:
        d_fee, free_min, p_fee = int(args[0]), int(args[1]), int(args[2])
    except ValueError:
        await update.message.reply_text("<b>❌ Enter 3 numbers, e.g. <code>/setfees 49 799 23</code></b>", parse_mode=ParseMode.HTML)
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


def _render_watchlist_bundle(db, chat_id: int, store: str = "all", page: int = 0) -> Tuple[str, str, InlineKeyboardMarkup]:
    store = store if store in _VALID_STORES else "all"
    watches = db.query(UserWatch).filter(UserWatch.chat_id == chat_id).order_by(UserWatch.id.desc()).all()
    all_prods = [w.product for w in watches if w.product]
    counts = {st: 0 for st in _VALID_STORES}
    counts["all"] = len(all_prods)
    for pr in all_prods:
        pl = (getattr(pr, "platform", "ajio") or "ajio").lower()
        if pl in counts:
            counts[pl] += 1

    filtered = all_prods if store == "all" else [pr for pr in all_prods if (getattr(pr, "platform", "ajio") or "ajio").lower() == store]
    total = len(filtered)
    total_pages = max(1, (total + WL_PAGE_SIZE - 1) // WL_PAGE_SIZE)
    page = max(0, min(int(page or 0), total_pages - 1))
    start = page * WL_PAGE_SIZE
    page_items = filtered[start : start + WL_PAGE_SIZE]

    tab_labels = [("all", "All"), ("ajio", "Ajio"), ("myntra", "Myn"), ("flipkart", "FK"), ("amazon", "Amz")]
    tab_row = [
        styled_btn(
            f"{'✓ ' if store == k else ''}{lbl} ({counts[k]})",
            callback_data=f"wl_pg:{k}:0",
            style="success" if store == k else "primary",
        )
        for k, lbl in tab_labels
        if k == "all" or counts[k] > 0 or store == k
    ]
    buttons: List[List[InlineKeyboardButton]] = [tab_row[:5]] if tab_row else []

    if not page_items:
        rich_e = f"<p><b>📋 WATCHLIST ({store.upper()}) · 0 ITEMS</b></p><p><b>No products in this filter yet. Paste any store link to start tracking!</b></p>"
        fb_e = f"<b>📋 WATCHLIST ({store.upper()})</b>\n<b>No products in this filter yet. Paste any store link in chat!</b>"
        buttons.append([styled_btn("🏠 Home", callback_data="menu:home", style="primary")])
        return rich_e, fb_e, InlineKeyboardMarkup(buttons)

    lines = [f"<b>📋 WATCHLIST · {store.upper()} ({total}) · Page {page + 1}/{total_pages}</b>\n"]
    t_rows = ["<tr><th><b>#</b></th><th><b>Product</b></th><th><b>Final</b></th><th><b>Alert</b></th></tr>"]
    for i, p in enumerate(page_items):
        idx = start + i + 1
        plat = (getattr(p, "platform", "ajio") or "ajio").lower()
        sizes = json.loads(p.sizes_json or "[]")
        al = _get_user_alert(db, chat_id, p.id)
        al_tag = f" · 🔔 {al.check_interval_min or 5}m" if al else ""
        al_cell = f"🟢 {al.check_interval_min or 5}m" if al else "⚪ Off"
        col_s = f" [{p.color}]" if getattr(p, "color", "") else ""
        short_t = (p.title[:30] + "…") if len(p.title) > 31 else p.title
        if is_product_out_of_stock(sizes):
            st = f"⛔ Sold Out{al_tag}"
            p_cell = "⛔ Sold Out"
            btn_lbl = f"{idx}. {p.brand}{col_s} · Sold Out"
        else:
            st = f"Live ₹{p.current_price:,} → Final ₹{p.final_payable:,}{al_tag}"
            p_cell = f"🟢 ₹{p.final_payable:,}"
            btn_lbl = f"{idx}. {p.brand}{col_s} · ₹{p.final_payable:,}"
        lines.append(f"<b>{idx}. {html.escape(p.brand)}{html.escape(col_s)} — {html.escape(short_t)}\n   {st}</b>")
        t_rows.append(
            f"<tr><td><b>{idx}</b></td><td><b>{get_platform_meta(plat)['icon']} {html.escape(p.brand + col_s)}</b></td><td><b>{p_cell}</b></td><td><b>{al_cell}</b></td></tr>"
        )
        buttons.append([styled_btn(btn_lbl[:48], callback_data=f"open:{p.id}", style="primary", icon_custom_emoji_id=_logo_id(plat, db=db))])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(styled_btn("◀️ Prev", callback_data=f"wl_pg:{store}:{page - 1}", style="primary"))
        nav.append(styled_btn(f"📄 {page + 1}/{total_pages}", callback_data="noop", style="primary"))
        if page + 1 < total_pages:
            nav.append(styled_btn("Next ▶️", callback_data=f"wl_pg:{store}:{page + 1}", style="primary"))
        buttons.append(nav)

    buttons.append([
        styled_btn("⚡ Check All Live", callback_data="menu:checknow", style="primary"),
        styled_btn("🏠 Home", callback_data="menu:home", style="primary"),
    ])
    fb_html = "\n".join(lines)[:3900]
    rich_html = f"<p><b>📋 WATCHLIST · {store.upper()} · {total} ITEM(S) (Page {page + 1}/{total_pages})</b></p><table>{''.join(t_rows)}</table>"
    return rich_html, fb_html, InlineKeyboardMarkup(buttons)


async def _send_watchlist(chat_id: int, reply_fn, bot=None, store: str = "all", page: int = 0):
    db = SessionLocal()
    try:
        rich_html, fb_html, kb = _render_watchlist_bundle(db, chat_id, store=store, page=page)
        if bot is not None:
            await _send_rich_html(bot, chat_id, rich_html, fb_html, reply_markup=kb)
        else:
            await reply_fn(fb_html, parse_mode=ParseMode.HTML, reply_markup=kb)
    finally:
        db.close()


def _render_alerts_bundle(db, chat_id: int, store: str = "all", page: int = 0) -> Tuple[str, str, InlineKeyboardMarkup]:
    store = store if store in _VALID_STORES else "all"
    all_alerts = db.query(Alert).filter(Alert.chat_id == chat_id).order_by(Alert.id.desc()).all()
    counts = {st: 0 for st in _VALID_STORES}
    counts["all"] = len(all_alerts)
    for a in all_alerts:
        pl = (getattr(a.product, "platform", "ajio") if a.product else "ajio") or "ajio"
        pl = pl.lower()
        if pl in counts:
            counts[pl] += 1

    filtered = all_alerts if store == "all" else [
        a for a in all_alerts if ((getattr(a.product, "platform", "ajio") if a.product else "ajio") or "ajio").lower() == store
    ]
    active_cnt = sum(1 for a in filtered if a.is_active)
    paused_cnt = len(filtered) - active_cnt
    total = len(filtered)
    total_pages = max(1, (total + AL_PAGE_SIZE - 1) // AL_PAGE_SIZE)
    page = max(0, min(int(page or 0), total_pages - 1))
    start = page * AL_PAGE_SIZE
    page_items = filtered[start : start + AL_PAGE_SIZE]

    tab_labels = [("all", "All"), ("ajio", "Ajio"), ("myntra", "Myn"), ("flipkart", "FK"), ("amazon", "Amz")]
    tab_row = [
        styled_btn(
            f"{'✓ ' if store == k else ''}{lbl} ({counts[k]})",
            callback_data=f"al_pg:{k}:0",
            style="success" if store == k else "primary",
        )
        for k, lbl in tab_labels
        if k == "all" or counts[k] > 0 or store == k
    ]
    buttons: List[List[InlineKeyboardButton]] = [tab_row[:5]] if tab_row else []

    bulk_row = []
    if active_cnt > 0:
        bulk_row.append(styled_btn(f"⏸️ Pause All ({active_cnt})", callback_data=f"al_bulk:pause:{store}:{page}", style="danger"))
    if paused_cnt > 0:
        bulk_row.append(styled_btn(f"▶️ Resume All ({paused_cnt})", callback_data=f"al_bulk:resume:{store}:{page}", style="success"))
    if bulk_row:
        buttons.append(bulk_row)

    if not page_items:
        rich_e = f"<p><b>🔔 ALERTS CENTER ({store.upper()}) · 0 ALERTS</b></p><p><b>No alerts set yet. Open any product and tap 🔔 Set Alert.</b></p>"
        fb_e = "<b>No alerts set yet. Open any product and tap 🔔 Set Alert.</b>"
        buttons.append([styled_btn("🏠 Home", callback_data="menu:home", style="primary")])
        return rich_e, fb_e, InlineKeyboardMarkup(buttons)

    lines = [f"<b>🔔 ALERTS CENTER · {store.upper()} ({total}) · Page {page + 1}/{total_pages}</b>\n"]
    t_rows = ["<tr><th><b>#</b></th><th><b>Product</b></th><th><b>Rule</b></th><th><b>Status</b></th></tr>"]
    for i, a in enumerate(page_items):
        idx = start + i + 1
        p = a.product
        pname = f"{p.brand} {p.title[:22]}" if p else f"Product #{a.product_id}"
        snoozed = _as_utc(getattr(a, "snoozed_until", None))
        is_snz = bool(snoozed and datetime.now(timezone.utc) < snoozed)
        dot = "🔕 Snoozed" if (a.is_active and is_snz) else ("🟢 On" if a.is_active else "⏸ Paused")
        mins = a.check_interval_min or 5
        rule = f"{_fmt_price_cond(a.target_price)} · {_fmt_size_cond(a.target_size)} · {mins}m"
        lines.append(f"<b>{dot} {html.escape(pname)}\n   {html.escape(rule)}</b>")
        t_rows.append(
            f"<tr><td><b>{idx}</b></td><td><b>{html.escape((f'{p.brand} · {p.title[:22]}' + (f' [{p.color}]' if getattr(p, 'color', '') else '')) if p else f'#{a.product_id}')}</b></td><td><b>{html.escape(rule)}</b></td><td><b>{dot}</b></td></tr>"
        )
        buttons.append([styled_btn(f"⚙️ {idx}. {pname[:24]} ({mins}m)", callback_data=f"al_mg:{a.id}", style="primary")])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(styled_btn("◀️ Prev", callback_data=f"al_pg:{store}:{page - 1}", style="primary"))
        nav.append(styled_btn(f"📄 {page + 1}/{total_pages}", callback_data="noop", style="primary"))
        if page + 1 < total_pages:
            nav.append(styled_btn("Next ▶️", callback_data=f"al_pg:{store}:{page + 1}", style="primary"))
        buttons.append(nav)

    buttons.append([
        styled_btn("📦 Watchlist", callback_data="wl_pg:all:0", style="primary"),
        styled_btn("🏠 Home", callback_data="menu:home", style="primary"),
    ])
    fb_html = "\n".join(lines)[:3900]
    rich_html = f"<p><b>🔔 ALERTS CENTER · {store.upper()} · {total} ALERT(S) (Page {page + 1}/{total_pages})</b></p><table>{''.join(t_rows)}</table>"
    return rich_html, fb_html, InlineKeyboardMarkup(buttons)


async def _send_alerts(chat_id: int, reply_fn, bot=None, store: str = "all", page: int = 0):
    db = SessionLocal()
    try:
        rich_html, fb_html, kb = _render_alerts_bundle(db, chat_id, store=store, page=page)
        if bot is not None:
            await _send_rich_html(bot, chat_id, rich_html, fb_html, reply_markup=kb)
        else:
            await reply_fn(fb_html, parse_mode=ParseMode.HTML, reply_markup=kb)
    finally:
        db.close()


async def _send_logs_txt_export(
    chat_id: int,
    bot,
    start_utc: Optional[datetime] = None,
    end_utc: Optional[datetime] = None,
    range_label: str = "all",
) -> None:
    """Exports ActivityLog rows in the requested UTC/IST date range as a clean UTF-8 .txt file."""
    db = SessionLocal()
    try:
        q = db.query(ActivityLog).order_by(ActivityLog.created_at.asc())
        if start_utc is not None:
            q = q.filter(ActivityLog.created_at >= start_utc)
        if end_utc is not None:
            q = q.filter(ActivityLog.created_at <= end_utc)
        rows = q.all()
        if not rows:
            await bot.send_message(
                chat_id=chat_id,
                text=f"<b>📭 No log entries found for range: {html.escape(range_label)}</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[styled_btn("📜 Back to Logs", callback_data="logs:all:0", style="primary")]]),
            )
            return

        total_cr = sum(int(r.credits_used or 0) for r in rows)
        now_ist = datetime.now(IST)
        out_lines = [
            "======================================================================",
            f"DMRX ALERT — BOT ACTIVITY LOGS ({range_label.upper()})",
            f"Exported: {now_ist.strftime('%d %b %Y, %I:%M:%S %p IST')}",
            f"Entries : {len(rows)} | Total Credits Used: -{total_cr:,} cr",
            "======================================================================",
            "",
        ]
        for idx, r in enumerate(rows, 1):
            dt = _as_utc(r.created_at)
            ts_s = dt.astimezone(IST).strftime("%Y-%m-%d %I:%M:%S %p IST") if dt else "N/A"
            cr_s = f"-{int(r.credits_used or 0)}cr" if int(r.credits_used or 0) > 0 else "0cr"
            ev = (r.event_type or "INFO").upper()
            st = (r.status or "OK").upper()
            pt = (r.product_title or "").strip()
            det = (r.details or "").strip()
            url_s = (r.site_url or "").strip()
            out_lines.append(f"[{idx:04d}] [{ts_s}] [{ev}] [{st}] [{cr_s}]")
            if pt:
                out_lines.append(f"       Product : {pt}")
            if det:
                out_lines.append(f"       Details : {det}")
            if url_s:
                out_lines.append(f"       URL     : {url_s}")
            out_lines.append("")

        safe_lbl = re.sub(r"[^a-zA-Z0-9_-]+", "_", range_label.strip().lower()).strip("_") or "all"
        fname = f"dmrx_logs_{safe_lbl}_{now_ist.strftime('%Y%m%d_%H%M')}.txt"
        bio = io.BytesIO("\n".join(out_lines).encode("utf-8"))
        bio.name = fname
        await bot.send_document(
            chat_id=chat_id,
            document=bio,
            filename=fname,
            caption=f"<b>📥 Bot Logs Export ({html.escape(range_label)})</b>\n<b>📊 {len(rows)} entries · 💳 -{total_cr:,} cr</b>",
            parse_mode=ParseMode.HTML,
        )
    finally:
        db.close()


async def _send_csv_export(chat_id: int, bot):
    db = SessionLocal()
    try:
        watches = db.query(UserWatch).filter(UserWatch.chat_id == chat_id).all()
        if not watches:
            await bot.send_message(chat_id, "<b>No tracked products to export.</b>", parse_mode=ParseMode.HTML)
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
            await bot.send_message(chat_id, "<b>No tracked products to export.</b>", parse_mode=ParseMode.HTML)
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
            f"Generated: {datetime.now(IST).strftime('%Y-%m-%d %I:%M %p IST')}\\\\[6pt]\n"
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
    if not await _ensure_access(update, context):
        return
    await _send_watchlist(update.effective_chat.id, update.message.reply_text, bot=context.bot)


async def cmd_alerts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _ensure_access(update, context):
        return
    await _send_alerts(update.effective_chat.id, update.message.reply_text, bot=context.bot)


async def cmd_export_csv(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _ensure_access(update, context):
        return
    await _send_csv_export(update.effective_chat.id, context.bot)


async def cmd_export_latex(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _ensure_access(update, context):
        return
    await _send_latex_export(update.effective_chat.id, context.bot)


async def cmd_checknow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    wait = await update.message.reply_text("<b>⏳ Checking all tracked products live...</b>", parse_mode=ParseMode.HTML)
    count = await run_scheduled_checks(context, force_all=True)
    await _edit_card(wait, f"<b>✅ Check complete! {count} product(s) updated live.</b>", InlineKeyboardMarkup([[styled_btn("📡 View Status", callback_data="menu:status", style="primary")]]))


async def cmd_debug_last(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    if not LAST_RAW_DEBUG:
        await update.message.reply_text("<b>No live fetch yet. Paste a product link first.</b>", parse_mode=ParseMode.HTML)
        return
    payload = json.dumps(LAST_RAW_DEBUG, indent=2, default=str)[:3500]
    await update.message.reply_text(
        f"<b>🛠️ Last Live Fetch Debug:</b>\n<blockquote><b><code>{html.escape(payload)}</code></b></blockquote>",
        parse_mode=ParseMode.HTML,
    )


# ==================== MESSAGE HANDLERS ====================
async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    doc = update.message.document if update.message else None
    if not doc:
        return
    _fname = (doc.file_name or "").lower()
    _mime = (doc.mime_type or "").lower()
    if _mime.startswith("image/") or _fname.endswith((".jpg", ".jpeg", ".png", ".webp", ".heic")):
        await handle_tag_photo(update, context)
        return
    if not _fname.endswith(".json"):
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


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE, _override_text: Optional[str] = None):
    chat_id = update.effective_chat.id
    ok = await _ensure_access(chat_id, update.effective_user, context, reply_fn=update.message.reply_text)
    if not ok:
        return
    text = (_override_text if _override_text is not None else (update.message.text or update.message.caption or "")).strip()

    # Handle persistent bottom quick-nav bar taps
    if text == "➕ Add Product":
        await update.message.reply_text(
            "<b>➕ ADD PRODUCT</b>\n<blockquote><b>Paste any Ajio, Amazon, Flipkart, or Myntra product link (or share message). You can send up to 25 links at once.</b></blockquote>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[styled_btn("⬅️ Back", callback_data="menu:home", style="primary")]]),
        )
        return
    if text == "❓ Help":
        await update.message.reply_text(
            "<b>❓ HOW TO USE DMRX ALERT</b>\n<blockquote><b>"
            "1. Paste any Ajio, Amazon, Flipkart, or Myntra product link.\n"
            "2. Check live price, stock, sizes, colours &amp; coupons.\n"
            "3. Tap 🔔 Set Alert to get notified on price drops or restocks."
            "</b></blockquote>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[styled_btn("⬅️ Back", callback_data="menu:home", style="primary")]]),
        )
        return
    if text == "👑 Admin Panel":
        if _is_admin(chat_id):
            db = SessionLocal()
            try:
                rich_h, fb_h, kb = _render_admin_dashboard_bundle(db)
            finally:
                db.close()
            await _send_rich_html(context.bot, chat_id, rich_h, fb_h, reply_markup=kb)
        return
    if text == "📦 Watchlist":
        await _send_watchlist(chat_id, update.message.reply_text, bot=context.bot)
        return
    if text == "🔔 Alerts":
        await _send_alerts(chat_id, update.message.reply_text, bot=context.bot)
        return
    if text == "📡 Live Status":
        if _is_admin(chat_id):
            rich_h, fb_h, kb = _render_status_rich_bundle(chat_id)
            await _send_rich_html(context.bot, chat_id, rich_h, fb_h, reply_markup=kb)
        return
    if text == "📜 Bot Logs":
        if _is_admin(chat_id):
            rich_h, fb_h, kb = _render_logs_rich_bundle("all", 0)
            await _send_rich_html(context.bot, chat_id, rich_h, fb_h, reply_markup=kb)
        return
    if text == "⚙️ Settings":
        if _is_admin(chat_id):
            rich_h, fb_h, kb = settings_menu_rich_bundle()
            await _send_rich_html(context.bot, chat_id, rich_h, fb_h, reply_markup=kb)
        return
    if text == "⚡ Check All Live":
        if _is_admin(chat_id):
            await cmd_checknow(update, context)
        return

    # 1) Pending Input Modes
    if chat_id in PENDING_INPUT:
        state_obj = PENDING_INPUT.pop(chat_id)
        mode = state_obj.get("mode")

        if mode == "ai_chat":
            if not _is_admin(chat_id):
                return
            if text.lower() in ("exit", "stop", "bye", "band", "cancel"):
                await update.message.reply_text("<b>✅ AI Chat mode band kar diya.</b>", parse_mode=ParseMode.HTML)
                return
            # Stay in continuous AI chat mode until user taps Exit or /cancel
            PENDING_INPUT[chat_id] = {"mode": "ai_chat"}
            await _handle_ai_chat_query(update, context, text)
            return

        if mode == "ocr_key":
            if not _is_admin(chat_id):
                return
            ok_key = text.strip()
            if ok_key.lower() in ("clear", "remove", "delete", "off"):
                _odb = SessionLocal()
                try:
                    set_setting(_odb, "ocrspace_api_key", "")
                finally:
                    _odb.close()
                await update.message.reply_text("<b>🗑️ OCR.Space key cleared.</b>", parse_mode=ParseMode.HTML)
                return
            if len(ok_key) < 6:
                await update.message.reply_text("<b>❌ Invalid OCR key. Dobara <code>/ocrkey</code> try karo.</b>", parse_mode=ParseMode.HTML)
                return
            _odb = SessionLocal()
            try:
                set_setting(_odb, "ocrspace_api_key", ok_key)
            finally:
                _odb.close()
            try:
                await update.message.delete()
            except Exception:
                pass
            await update.message.reply_text("<b>✅ OCR.Space Key Saved!</b> Ab tag photo bhejo.", parse_mode=ParseMode.HTML)
            return

        if mode == "gemini_key":
            if not _is_admin(chat_id):
                return
            gk = text.strip()
            if gk.lower() in ("clear", "remove", "delete", "off"):
                _gdb = SessionLocal()
                try:
                    set_setting(_gdb, "gemini_api_key", "")
                finally:
                    _gdb.close()
                await update.message.reply_text("<b>🗑️ Gemini API key cleared.</b>", parse_mode=ParseMode.HTML)
                return
            if not (len(gk) >= 20 and re.match(r"^(?:AQ\.|AIza)[A-Za-z0-9._-]+$", gk)):
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text("<b>❌ Invalid Gemini API key.</b> It should start with <code>AQ....</code> or <code>AIza...</code> (or send <code>/cancel</code>).", parse_mode=ParseMode.HTML)
                return
            _gdb = SessionLocal()
            try:
                set_setting(_gdb, "gemini_api_key", gk)
            finally:
                _gdb.close()
            try:
                await update.message.delete()
            except Exception:
                pass
            await update.message.reply_text(
                "<b>✅ Gemini API Key Saved!</b>\n<blockquote><b>Ab koi bhi Ajio/Reliance store tag ki photo seedha bot me bhejo — ART number auto-detect hoke product track ho jayega.</b></blockquote>",
                parse_mode=ParseMode.HTML,
                reply_markup=main_menu_keyboard(chat_id),
            )
            return

        if mode == "exp_query":
            if not _is_admin(chat_id):
                return
            q_str = re.sub(r"\s+", " ", text).strip()
            if len(q_str) < 2:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text("<b>❌ Enter a valid search keyword (e.g. <code>PERFORMAX jacket for men</code>).</b>", parse_mode=ParseMode.HTML)
                return
            PENDING_INPUT[chat_id] = {"mode": "exp_price", "store": state_obj.get("store", "ajio"), "query": q_str}
            r_h, f_h, kb_p = _render_exp_price_bundle(q_str)
            await _send_rich_html(context.bot, chat_id, r_h, f_h, reply_markup=kb_p)
            return

        if mode == "exp_price":
            if not _is_admin(chat_id):
                return
            lo, hi = _parse_price_range_input(text)
            if lo is None:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text("<b>❌ Enter a valid price range (e.g. <code>500-1500</code>, <code>under 1200</code>, or <code>any</code>).</b>", parse_mode=ParseMode.HTML)
                return
            q_str = state_obj.get("query", "")
            PENDING_INPUT[chat_id] = {"mode": "exp_size", "store": state_obj.get("store", "ajio"), "query": q_str, "min_p": lo, "max_p": hi}
            r_h, f_h, kb_sz = _render_exp_size_bundle(q_str, lo, hi)
            await _send_rich_html(context.bot, chat_id, r_h, f_h, reply_markup=kb_sz)
            return

        if mode == "exp_size":
            if not _is_admin(chat_id):
                return
            sz_f = _parse_size_filter_input(text)
            q_str = state_obj.get("query", "")
            lo = int(state_obj.get("min_p") or 0)
            hi = int(state_obj.get("max_p") or 0)
            sz_tag = f" (Size {html.escape(sz_f)})" if sz_f else ""
            s_msg = await update.message.reply_text(
                f"<b>⚡ ▰▱▱▱▱ 20% · Searching Ajio for {html.escape(q_str[:32])}{sz_tag}…</b>",
                parse_mode=ParseMode.HTML,
            )
            _t = asyncio.create_task(_run_exp_ajio_search(context.bot, chat_id, q_str, lo, hi, s_msg, size_filter=sz_f))
            _BG_SCRAPE_TASKS.add(_t)
            _t.add_done_callback(_BG_SCRAPE_TASKS.discard)
            return

        if mode == "proxy_add":
            if not _is_admin(chat_id):
                return
            db = SessionLocal()
            try:
                added, total = _add_proxies(db, text)
                rich_h, fb_h, kb = _render_proxy_manager_bundle(db, 0)
            finally:
                db.close()
            hdr_r = f"<p><b>✅ Added {added} proxy(s) (Total: {total}) · Tap Test All Live.</b></p>"
            hdr_f = f"<b>✅ Added {added} proxy(s) (Total: {total}) · Tap Test All Live.</b>\n\n"
            await _send_rich_html(context.bot, chat_id, hdr_r + rich_h, hdr_f + fb_h, reply_markup=kb)
            return

        if mode in ("aff_set_amz", "aff_set_fk", "aff_set_tpl"):
            if not _is_admin(chat_id):
                return
            val = text.strip()
            db_a = SessionLocal()
            try:
                if mode == "aff_set_amz":
                    if not re.match(r"^[A-Za-z0-9._-]{2,64}$", val):
                        PENDING_INPUT[chat_id] = state_obj
                        await update.message.reply_text("<b>❌ Valid Amazon tag bhejo (e.g. <code>dmrx-21</code>).</b>", parse_mode=ParseMode.HTML)
                        return
                    set_setting(db_a, "aff_amazon_tag", val)
                    set_setting(db_a, "aff_enabled", "1")
                elif mode == "aff_set_fk":
                    if not re.match(r"^[A-Za-z0-9._-]{2,64}$", val):
                        PENDING_INPUT[chat_id] = state_obj
                        await update.message.reply_text("<b>❌ Valid Flipkart Affiliate ID bhejo.</b>", parse_mode=ParseMode.HTML)
                        return
                    set_setting(db_a, "aff_flipkart_id", val)
                    set_setting(db_a, "aff_enabled", "1")
                else:
                    if not val.startswith("https://") or ("{url}" not in val and "{raw_url}" not in val):
                        PENDING_INPUT[chat_id] = state_obj
                        await update.message.reply_text(
                            "<b>❌ Template <code>https://</code> se start hona chahiye aur usme <code>{url}</code> hona chahiye.</b>",
                            parse_mode=ParseMode.HTML,
                        )
                        return
                    set_setting(db_a, "aff_custom_tpl", val)
                    set_setting(db_a, "aff_enabled", "1")
                rich_h, fb_h, kb = _render_affiliate_menu_bundle(db_a)
            finally:
                db_a.close()
            await _send_rich_html(context.bot, chat_id, "<p><b>✅ Saved &amp; Affiliate Links Enabled!</b></p>" + rich_h, "<b>✅ Saved &amp; Affiliate Links Enabled!</b>\n\n" + fb_h, reply_markup=kb)
            return

        if mode == "wv_set_link":
            if not _is_admin(chat_id):
                return
            m_link = re.search(r"https://[^\s<>\"']+", text)
            if not m_link:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text(
                    "<b>❌ Send a valid <code>https://</code> link (e.g. <code>https://dashboard.scraperapi.com</code> or <code>MySite | https://...</code>).</b>",
                    parse_mode=ParseMode.HTML,
                )
                return
            link_u = m_link.group(0).rstrip(".,);]")
            lbl_part = text.split("|", 1)[0].strip() if "|" in text else ""
            if lbl_part.startswith("http"):
                lbl_part = ""
            db = SessionLocal()
            try:
                _set_webview_url(db, link_u)
                _add_webview_bookmark(db, lbl_part, link_u)
                r_h, f_h, kb_sw = _render_scraper_webview_bundle(db)
            finally:
                db.close()
            PENDING_INPUT.pop(chat_id, None)
            hdr_r = "<p><b>✅ WebView link saved!</b></p>"
            hdr_f = "<b>✅ WebView link saved!</b>\n\n"
            await _send_rich_html(context.bot, chat_id, hdr_r + r_h, hdr_f + f_h, reply_markup=kb_sw)
            return

        if mode == "scraper_webview_link":
            if not _is_admin(chat_id):
                return
            PENDING_INPUT.pop(chat_id, None)
            m_link = re.search(r"https://[^\s<>\"']+", text)
            db = SessionLocal()
            try:
                active_u = _get_webview_url(db)
                if m_link:
                    link_u = m_link.group(0).rstrip(".,);]")
                    kb_link = InlineKeyboardMarkup([
                        [styled_btn("🌐 Open Link in WebView", web_app_url=link_u, style="success")],
                        [styled_btn("🌐 Open Saved WebView", web_app_url=active_u, style="primary"),
                         styled_btn("🔗 Change Link", callback_data="cfg:wv_link", style="primary")],
                        [styled_btn("＋ Add API Key(s)", callback_data="cfg:api_add", style="primary"),
                         styled_btn("← Settings", callback_data="menu:settings", style="primary")],
                    ])
                    await update.message.reply_text(
                        "<b>🌐 Tap below to open this link inside Telegram WebView:</b>",
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb_link,
                    )
                else:
                    r_h, f_h, kb_sw = _render_scraper_webview_bundle(db)
                    await _send_rich_html(context.bot, chat_id, r_h, f_h, reply_markup=kb_sw)
            finally:
                db.close()
            return

        if mode == "scraperapi_add":
            if not _is_admin(chat_id):
                return
            # Stay in rapid-add mode so owner can keep sending keys one after another!
            PENDING_INPUT[chat_id] = {"mode": "scraperapi_add"}
            raw_keys = [k.strip() for k in re.split(r"[\s,;]+", text) if len(k.strip()) >= 12 and not k.strip().startswith("http")]
            if not raw_keys:
                await update.message.reply_text(
                    "<b>❌ Paste a valid ScraperAPI key (or tap ✅ Done).</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("✅ Done", callback_data="cfg:api_done", style="primary")]]),
                )
                return
            db = SessionLocal()
            try:
                merged_keys, added_cnt = _add_scraperapi_keys(db, raw_keys)
                total_k = len(merged_keys)
                active_u = _get_webview_url(db)
            finally:
                db.close()
            last_m = mask_api_key(raw_keys[-1])
            msg_ok = (
                f"<b>✅ Added {added_cnt} key(s) (<code>{html.escape(last_m)}</code> · Total: {total_k}/{MAX_API_KEYS})</b>\n"
                "<b>Send next key directly, or tap ✅ Done when finished.</b>"
                if added_cnt > 0
                else f"<b>ℹ️ Key already in pool (Total: {total_k}/{MAX_API_KEYS}) — send next key or tap ✅ Done.</b>"
            )
            await update.message.reply_text(
                msg_ok,
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([
                    [styled_btn("🌐 Open WebView", web_app_url=active_u, style="success")],
                    [styled_btn("✅ Done (View Pool)", callback_data="cfg:api_done", style="primary"),
                     styled_btn("❌ Stop", callback_data="cfg:cancel", style="danger")],
                ]),
            )
            return

        if mode == "logs_dl_range":
            raw_r = text.strip()
            dates = re.findall(r"\d{4}-\d{2}-\d{2}", raw_r)
            if not dates:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text(
                    "<b>❌ Invalid date format.</b>\n"
                    "<blockquote><b>Send a single date: <code>2026-12-14</code>\n"
                    "Or a date range: <code>2026-12-10 to 2026-12-14</code></b></blockquote>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
                )
                return
            try:
                d1 = datetime.strptime(dates[0], "%Y-%m-%d").replace(tzinfo=IST)
                d2 = datetime.strptime(dates[1] if len(dates) >= 2 else dates[0], "%Y-%m-%d").replace(hour=23, minute=59, second=59, tzinfo=IST)
                if d2 < d1:
                    d1, d2 = d2.replace(hour=0, minute=0, second=0), d1.replace(hour=23, minute=59, second=59)
                lbl = f"{dates[0]}_to_{dates[1]}" if len(dates) >= 2 else dates[0]
                await _send_logs_txt_export(chat_id, context.bot, d1.astimezone(timezone.utc), d2.astimezone(timezone.utc), lbl)
            except Exception as exc:
                await update.message.reply_text(f"<b>❌ Date parse error: {html.escape(str(exc)[:80])}</b>", parse_mode=ParseMode.HTML)
            return

        if mode == "fees":
            if not _is_admin(chat_id):
                return
            nums = re.findall(r"\d+", text)
            if len(nums) != 3:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text("<b>❌ Send 3 numbers: <code>delivery free_min platform</code> (e.g. <code>49 799 23</code>)</b>", parse_mode=ParseMode.HTML)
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

        if mode == "user_credit_limit":
            if not _is_admin(chat_id):
                return
            digits = re.sub(r"[^\d]", "", text)
            if not digits:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text("<b>❌ Enter a number (0 = unlimited, e.g. 50):</b>", parse_mode=ParseMode.HTML)
                return
            lim_val = max(0, min(100000, int(digits)))
            target_uid = int(state_obj.get("target_uid") or 0)
            db = SessionLocal()
            try:
                u = db.query(BotUser).filter(BotUser.chat_id == target_uid).first()
                if u:
                    u.daily_credit_limit = lim_val
                    db.commit()
                r_h, f_h, kb_u = _render_admin_user_detail_bundle(db, target_uid)
            finally:
                db.close()
            lim_txt = "Unlimited" if lim_val == 0 else f"{lim_val}/day"
            await _send_rich_html(
                context.bot,
                chat_id,
                f"<p><b>✅ Daily credit limit updated to {lim_txt}.</b></p>" + r_h,
                f"<b>✅ Daily credit limit updated to {lim_txt}.</b>\n\n" + f_h,
                reply_markup=kb_u,
            )
            return

        if mode == "custom_speed":
            if not _is_admin(chat_id):
                return
            digits = re.sub(r"[^\d]", "", text)
            if not digits:
                PENDING_INPUT[chat_id] = state_obj
                await update.message.reply_text("<b>❌ Enter valid minutes (1–1440), e.g. <code>10</code>:</b>", parse_mode=ParseMode.HTML)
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
                await update.message.reply_text("<b>❌ Enter a valid price (e.g. <code>999</code> or <code>&lt;1000</code>) or /cancel.</b>", parse_mode=ParseMode.HTML)
                return
            target = int(digits)
            if re.search(r"^(?:<|below|under|less\s+than)", text.strip(), re.I) and target > 1:
                target = target - 1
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
                await update.message.reply_text("<b>❌ Enter valid minutes (1–1440), e.g. <code>5</code> or <code>10</code>:</b>", parse_mode=ParseMode.HTML)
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
                        _is_cpn_mode = (int(target_price or 0) == -1)
                        al = Alert(
                            chat_id=chat_id,
                            product_id=pid,
                            alert_type="coupon" if _is_cpn_mode else "combo",
                            target_price=target_price,
                            target_size=target_size,
                            check_interval_min=mins,
                            coupon_alert=_is_cpn_mode,
                            coupon_remove_alert=_is_cpn_mode,
                            last_seen_coupon=(p.best_coupon_code or "").strip().upper(),
                            last_seen_coupon_savings=int(p.best_coupon_savings or 0),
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

    # 2) Single or Bulk Multi-Platform URL Tracking (captures text, captions & Telegram link entities)
    _ent_urls = []
    for _ent in list(getattr(update.message, "entities", None) or []) + list(getattr(update.message, "caption_entities", None) or []):
        if getattr(_ent, "url", None):
            _ent_urls.append(str(_ent.url))
    urls = extract_all_supported_urls(text + (" " + " ".join(_ent_urls) if _ent_urls else ""))
    # Support Reliance / Ajio store-tag ART numbers (e.g. 443118128009, 443126332002, ART: 443118128009, 443118128_stone)
    if not urls:
        _art_raw = re.findall(r"(?:ART\s*[:#-]?\s*)?\b([4-7]\d{8}(?:\d{3})?(?:_[a-zA-Z0-9]+)?)\b", text or "", flags=re.I)
        _art_codes = []
        for _ac in _art_raw:
            _ac_l = _ac.strip()
            if _ac_l and _ac_l.lower() not in [x.lower() for x in _art_codes]:
                _art_codes.append(_ac_l)
        if _art_codes:
            _art_codes = _art_codes[:25]
            _art_msg = await update.message.reply_text(
                f"<b>🔎 Searching <code>{html.escape(', '.join(_art_codes[:3]))}</code>…</b>",
                parse_mode=ParseMode.HTML,
            )
            _adb = SessionLocal()
            try:
                _art_keys = _get_scraperapi_keys(_adb)
                _art_proxies = _get_proxies(_adb)
            finally:
                _adb.close()
            _resolved_urls = []
            _not_found_arts = []
            for _code in _art_codes:
                if "_" in _code:
                    _resolved_urls.append(f"https://www.ajio.com/p/{_code.lower()}")
                    continue
                _base9 = _code[:9]
                _found_u = ""
                _q_list = [_code, _base9] if len(_code) > 9 else [_code]
                for _aq in _q_list:
                    try:
                        _sr = await asyncio.wait_for(
                            search_ajio_products(
                                query=_aq,
                                page_size=15,
                                scraperapi_keys=_art_keys,
                                proxies=_art_proxies,
                                max_pages=1,
                            ),
                            timeout=20.0,
                        )
                        _items = (_sr.get("items") or []) if isinstance(_sr, dict) else []
                        for _it in _items:
                            _iu = str(_it.get("url") or "")
                            if _base9 in _iu and "/p/" in _iu:
                                _found_u = _iu
                                break
                        if not _found_u and _items and str(_items[0].get("url") or "").startswith("http"):
                            _found_u = str(_items[0]["url"])
                        if _found_u:
                            break
                    except Exception as _ae:
                        logger.info("ART search fallback for %s: %s", _aq, _ae)
                if _found_u:
                    _resolved_urls.append(_found_u)
                else:
                    _not_found_arts.append(_code)
            urls = _resolved_urls
            try:
                await _art_msg.delete()
            except Exception:
                pass
            if not urls and _not_found_arts:
                await update.message.reply_text(
                    f"<b>❌ <code>{html.escape(', '.join(_not_found_arts))}</code> Ajio par nahi mila.</b>",
                    parse_mode=ParseMode.HTML,
                )
                return
    if not urls:
        await update.message.reply_text(
            "<b>Paste any Ajio, Amazon, Flipkart, or Myntra link — or an Ajio ART No. (e.g. <code>443118128009</code>) — to track (or /start).</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(chat_id),
        )
        return

    # Enforce per-user daily credit limit before wasting any ScraperAPI credits
    _cdb = SessionLocal()
    try:
        cr_ok, cr_used_today, cr_lim = check_user_credit_limit(_cdb, chat_id, _is_admin(chat_id), _ist_today_str())
    finally:
        _cdb.close()
    if not cr_ok:
        await update.message.reply_text(
            f"<b>⚠️ Daily credit limit reached ({cr_used_today}/{cr_lim}).</b>\n"
            "<b>Try again tomorrow or ask the bot admin to increase your limit.</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Home", callback_data="menu:home", style="primary")]]),
        )
        return

    urls = urls[:25]
    share_hint = extract_share_title_hint(text) if len(urls) == 1 else ""
    _prog_frames = [
        f"<b>⚡ ▰▱▱▱▱ 15%  ·  Verifying {len(urls)} link(s)…</b>",
        "<b>⚡ ▰▰▱▱▱ 35%  ·  Fetching live store page…</b>",
        "<b>⚡ ▰▰▰▱▱ 60%  ·  Reading price, sizes &amp; stock…</b>",
        "<b>⚡ ▰▰▰▰▱ 85%  ·  Checking coupons &amp; final bill…</b>",
        "<b>⚡ ▰▰▰▰▱ 95%  ·  Almost ready…</b>",
    ]
    status_msg = await update.message.reply_text(_prog_frames[0], parse_mode=ParseMode.HTML)

    async def _bg_scrape_links():
        t0_scrape = time.monotonic()
        sem = asyncio.Semaphore(3)

        async def _scrape_one(u: str):
            async with sem:
                local_db = SessionLocal()
                try:
                    p_obj = await upsert_and_scrape_product(local_db, u, chat_id=chat_id, title_hint=share_hint)
                    return p_obj.id, None
                except Exception as exc:
                    return None, (u, str(exc))
                finally:
                    local_db.close()

        try:
            results = await _run_with_spinner(
                context.bot,
                chat_id,
                status_msg,
                _prog_frames,
                asyncio.gather(*(_scrape_one(u) for u in urls)),
                done_text="<b>✅ ▰▰▰▰▰ 100%  ·  Ready!</b>",
            )
            elapsed_sec = round(time.monotonic() - t0_scrape, 1)
            ok_ids = [pid for pid, err in results if pid is not None]
            failed = [err for pid, err in results if err is not None]

            db = SessionLocal()
            try:
                success = [db.query(Product).filter(Product.id == pid).first() for pid in ok_ids]
                success = [p for p in success if p is not None]
                if len(urls) == 1 and success:
                    p = success[0]
                    sel = SELECTED_COUPON.get((chat_id, p.id), "")
                    await _send_product_card(
                        context.bot,
                        chat_id,
                        p,
                        db,
                        selected_coupon=sel,
                        delete_msg=status_msg,
                        keep_prev=True,
                        scrape_sec=elapsed_sec,
                    )
                    return

                lines = [f"<b>✅ Track Complete ({len(success)}/{len(urls)} added):</b>\n"]
                buttons = []
                for p in success:
                    sizes_arr = json.loads(p.sizes_json or "[]")
                    if is_product_out_of_stock(sizes_arr):
                        lines.append(f"<b>• {html.escape(p.brand)} — {html.escape(p.title[:35])} | Out of Stock</b>")
                        buttons.append([styled_btn(f"{p.brand} · Sold Out", callback_data=f"open:{p.id}", style="primary")])
                    else:
                        lines.append(f"<b>• {html.escape(p.brand)} — {html.escape(p.title[:35])} | Final: ₹{p.final_payable:,}</b>")
                        buttons.append([styled_btn(f"{p.brand} · ₹{p.final_payable:,}", callback_data=f"open:{p.id}", style="primary")])
                if failed:
                    lines.append(f"\n<b>❌ Couldn't open link ({len(failed)}): {html.escape(failed[0][1][:220])}</b>")
                    if _is_admin(chat_id):
                        buttons.append([styled_btn("Settings", callback_data="menu:settings", style="success")])
                buttons.append([styled_btn("Home", callback_data="menu:home", style="primary")])
                await _edit_card(status_msg, "\n".join(lines), InlineKeyboardMarkup(buttons[:14]))
            finally:
                db.close()
        except Exception as bg_exc:
            logger.warning("Background scrape failed: %s", bg_exc)
            try:
                await _edit_card(
                    status_msg,
                    f"<b>❌ Scrape error: {html.escape(str(bg_exc)[:200])}</b>",
                    InlineKeyboardMarkup([[styled_btn("Home", callback_data="menu:home", style="primary")]]),
                )
            except Exception:
                pass

    _bg_task = asyncio.create_task(_bg_scrape_links())
    _BG_SCRAPE_TASKS.add(_bg_task)
    _bg_task.add_done_callback(_BG_SCRAPE_TASKS.discard)


def _render_bill_card_and_kb(p: Product, db, selected_coupon: str = ""):
    coupons = json.loads(p.coupons_json or "[]")
    d_cfg, free_min_cfg, p_cfg = _plat_fees(db, getattr(p, "platform", ""), getattr(p, "url", ""))
    bill = calculate_final_bill(
        p.current_price, coupons, d_cfg, free_min_cfg, p_cfg, selected_coupon=selected_coupon
    )
    evs = bill["evaluated_coupons"]
    active_code = bill["best_coupon_code"].upper()

    coup_lines = []
    bank_lines = []
    coupon_btns = []
    for ev in sorted(evs, key=lambda x: (bool(x.get("is_bank_offer")), not x["eligible"], x["is_free_deliv"], -x["savings"])):
        code = ev["code"]
        esc_code = html.escape(code)
        is_bank = bool(ev.get("is_bank_offer"))
        raw_desc = str(ev.get("description") or "").strip()
        desc_line = f"\n   <b>↳ {html.escape(raw_desc[:110])}</b>" if raw_desc else ""
        target_list = bank_lines if is_bank else coup_lines

        if ev["is_free_deliv"] and ev["eligible"]:
            target_list.append(f"<b>• <code>{esc_code}</code> — FREE Delivery ✅</b>{desc_line}")
        elif ev["eligible"] and ev["savings"] > 0:
            fp = max(0, p.current_price - ev["savings"]) + bill["platform_fee"]
            is_active = (code.upper() == active_code)
            mark = "✅ " if is_active else ("💳 " if is_bank else "🎟️ ")
            target_list.append(f"<b>{mark}<code>{esc_code}</code>  ·  Save ₹{ev['savings']:,} → Final ₹{fp:,}</b>{desc_line}")
            coupon_btns.append(
                styled_btn(
                    f"{'✓ ' if is_active else ''}{code[:14]} · ₹{fp:,}",
                    callback_data=f"apply_c:{p.id}:{code[:20]}",
                    style="success" if is_active else "primary",
                )
            )
        elif not ev["eligible"]:
            mq = int(ev.get("min_qty") or 1)
            sf = int(ev.get("shortfall") or 0)
            if mq > 1:
                why = f"Buy {mq}"
                detail_why = f"Buy {mq} items"
            else:
                mp = int(ev.get("min_purchase") or 0)
                why = f"Min ₹{mp/1000:.1f}k" if mp >= 1000 else f"Min ₹{mp}"
                detail_why = f"{why} · Add ₹{sf:,} more" if sf > 0 else why
            target_list.append(f"<b>🔒 <code>{esc_code}</code> — {detail_why}</b>{desc_line}")
            coupon_btns.append(
                styled_btn(
                    f"🔒 {code[:12]} ({why})",
                    callback_data=f"apply_c:{p.id}:{code[:20]}",
                    style="danger",
                )
            )
        else:
            ev_desc = html.escape(raw_desc[:110] or "Available at store checkout")
            target_list.append(f"<b>• <code>{esc_code}</code> — {ev_desc}</b>")

    sections = []
    if coup_lines:
        sections.append("<b>🎟️ COUPON CODES</b>\n\n" + "\n\n".join(coup_lines[:5]))
    if bank_lines:
        sections.append("<b>💳 BANK &amp; CARD DISCOUNTS</b>\n\n" + "\n\n".join(bank_lines[:5]))
    body = "\n\n".join(sections) if sections else "<b>• No active coupons or bank offers found for this product.</b>"
    note = f"\n\n<b>⚠️ {html.escape(bill['coupon_note'])}</b>" if bill["coupon_note"] else ""
    deliv_s = "FREE" if bill["delivery_fee"] == 0 else f"₹{bill['delivery_fee']}"
    plat_s = f"  ·  Platform ₹{bill['platform_fee']}" if bill["platform_fee"] > 0 else ""

    cart_badge = "  ·  🛒 Cart Verified ✅" if any(ev.get("cart_verified") for ev in evs) else ""
    hdr_icon = "💳 OFFERS &amp; DISCOUNTS" if bank_lines and not coup_lines else "🎟️ COUPONS &amp; OFFERS"
    msg = (
        f"<b>{hdr_icon} — {html.escape(p.brand.upper())}{cart_badge}</b>\n\n"
        f"<b>🔥 Price: ₹{p.current_price:,}  ·  Delivery: {deliv_s}{plat_s}</b>\n\n"
        f"<blockquote>{body}</blockquote>"
        f"{note}\n\n"
        f"<b>✅ Final Payable: ₹{bill['final_payable']:,}</b>"
    )

    rows = []
    for i in range(0, len(coupon_btns[:6]), 2):
        rows.append(coupon_btns[i : i + 2])
    no_c_active = (selected_coupon == "__NONE__")
    no_c_bill = calculate_final_bill(p.current_price, coupons, d_cfg, free_min_cfg, p_cfg, selected_coupon="__NONE__")
    rows.append([
        styled_btn(
            f"{'✓ ' if no_c_active else ''}No Coupon · ₹{no_c_bill['final_payable']:,}",
            callback_data=f"apply_c:{p.id}:__NONE__",
            style="success" if no_c_active else "primary",
        )
    ])
    rows.append([
        styled_btn("← Product", callback_data=f"back_p:{p.id}", style="primary"),
        styled_btn(f"🛒 Buy on {get_platform_meta(getattr(p, 'platform', '') or detect_platform(p.url) or 'ajio')['name']}", url=p.url, style="success"),
    ])
    return msg, InlineKeyboardMarkup(rows)


# ==================== CALLBACK HANDLER (ZERO SILENT FAILURES) ====================
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not q or not q.message:
        return
    _raw_data = str(q.data or "")
    if not _raw_data.startswith(("exp:", "cmp:")):
        try:
            await q.answer()
        except Exception:
            pass
    chat_id = q.message.chat_id
    parts = (q.data or "").split(":")
    action = parts[0]

    if not (action == "adm" and _is_admin(chat_id)):
        ok = await _ensure_access(chat_id, q.from_user, context, reply_fn=q.message.reply_text)
        if not ok:
            return

    db = SessionLocal()
    try:
        if action == "wv":
            on_flag = (len(parts) > 1 and parts[1] == "1")
            webapp_app.set_webview(db, chat_id, on_flag)
            try:
                await q.answer("📱 Mini-App ON" if on_flag else "📱 Mini-App OFF")
            except Exception:
                pass
            _, kb = main_menu_caption(chat_id)
            try:
                await q.message.edit_reply_markup(reply_markup=kb)
            except Exception:
                await _send_home_screen(context.bot, chat_id, clean_prev=False)
            return
        if action == "cfg" and len(parts) > 1 and parts[1].startswith("ai_"):
            if not _is_admin(chat_id):
                await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                return
            sub_ai = parts[1]
            if sub_ai == "ai_menu":
                r_h, f_h, kb = _render_ai_menu_bundle(db)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb)
            elif sub_ai == "ai_setkey":
                PENDING_INPUT[chat_id] = {"mode": "gemini_key"}
                await q.message.reply_text(
                    "<b>🔑 PASTE GEMINI API KEY</b>\n<blockquote><b>Next message me apni Google AI Studio key (<code>AQ....</code> ya <code>AIza...</code>) paste kar do. Message auto-delete ho jayega.</b></blockquote>",
                    parse_mode=ParseMode.HTML,
                )
            elif sub_ai == "ai_clearkey":
                set_setting(db, "gemini_api_key", "")
                r_h, f_h, kb = _render_ai_menu_bundle(db)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb)
            elif sub_ai == "ai_diag":
                await cmd_diag(update, context)
            elif sub_ai == "ai_chat":
                PENDING_INPUT[chat_id] = {"mode": "ai_chat"}
                await q.message.reply_text(
                    "<b>💬 AI COPILOT CHAT ACTIVE</b>\n"
                    "<blockquote><b>Ab kuch bhi poochho ya bol ke kaam karwao — jaise:\n"
                    "• \"bot me kya problem hai?\"\n"
                    "• \"sab products check karo\"\n"
                    "• \"expired keys hatao\"\n"
                    "• \"interval 10 min kar do\"\n"
                    "• \"diag run karo\"\n\n"
                    "Band karne ke liye <code>/cancel</code> bhejo ya neeche Exit dabao.</b></blockquote>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Exit AI Chat", callback_data="cfg:ai_exit", style="danger")]]),
                )
            elif sub_ai == "ai_exit":
                PENDING_INPUT.pop(chat_id, None)
                await q.message.reply_text("<b>✅ AI Chat mode band kar diya.</b>", parse_mode=ParseMode.HTML)
            return
        if action == "adm":
            if not _is_admin(chat_id):
                await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                return
            sub = parts[1] if len(parts) > 1 else "dash"
            if sub == "dash":
                r_h, f_h, kb = _render_admin_dashboard_bundle(db)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb)
            elif sub in ("users", "pending"):
                r_h, f_h, kb = _render_admin_users_bundle(db, "pending" if sub == "pending" else "all")
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb)
            elif sub == "usage":
                r_h, f_h, kb = _render_admin_usage_bundle(db)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb)
            elif sub == "user" and len(parts) >= 3:
                uid = int(parts[2])
                r_h, f_h, kb = _render_admin_user_detail_bundle(db, uid)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb)
            elif sub == "links" and len(parts) >= 3:
                uid = int(parts[2])
                r_h, f_h, kb = _render_admin_user_links_bundle(db, uid)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb)
            elif sub == "ulogs" and len(parts) >= 3:
                uid = int(parts[2])
                u_fm = parts[3] if len(parts) >= 4 else "all"
                u_pg = int(parts[4]) if (len(parts) >= 5 and parts[4].isdigit()) else 0
                r_h, f_h, kb = _render_admin_user_logs_bundle(db, uid, filter_mode=u_fm, page=u_pg)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb)
            elif sub in ("allow", "deny", "block") and len(parts) >= 3:
                uid = int(parts[2])
                u = db.query(BotUser).filter(BotUser.chat_id == uid).first()
                if u:
                    u.status = "allowed" if sub == "allow" else "blocked"
                    db.commit()
                    try:
                        if sub == "allow":
                            await context.bot.send_message(
                                chat_id=uid,
                                text="<b>✅ Access approved! Send /start or paste any product link to begin.</b>",
                                parse_mode=ParseMode.HTML,
                                reply_markup=bottom_reply_keyboard(uid),
                            )
                        else:
                            await context.bot.send_message(
                                chat_id=uid,
                                text="<b>⛔ Your access request was declined by the admin.</b>",
                                parse_mode=ParseMode.HTML,
                            )
                    except Exception:
                        pass
                r_h, f_h, kb = _render_admin_user_detail_bundle(db, uid)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb)
            elif sub == "limit" and len(parts) >= 3:
                uid = int(parts[2])
                kb = InlineKeyboardMarkup([
                    [styled_btn("25 / day", callback_data=f"adm:setlim:{uid}:25", style="primary"),
                     styled_btn("50 / day", callback_data=f"adm:setlim:{uid}:50", style="primary")],
                    [styled_btn("100 / day", callback_data=f"adm:setlim:{uid}:100", style="primary"),
                     styled_btn("250 / day", callback_data=f"adm:setlim:{uid}:250", style="primary")],
                    [styled_btn("♾️ Unlimited", callback_data=f"adm:setlim:{uid}:0", style="success"),
                     styled_btn("✏️ Custom", callback_data=f"adm:setlim_c:{uid}", style="primary")],
                    [styled_btn("⬅️ Back", callback_data=f"adm:user:{uid}", style="primary")],
                ])
                await _edit_card(q.message, f"<b>🎯 SET DAILY CREDIT LIMIT</b>\n<b>User ID: <code>{uid}</code></b>", kb)
            elif sub == "setlim" and len(parts) >= 4:
                uid, lim_v = int(parts[2]), int(parts[3])
                u = db.query(BotUser).filter(BotUser.chat_id == uid).first()
                if u:
                    u.daily_credit_limit = max(0, lim_v)
                    db.commit()
                r_h, f_h, kb = _render_admin_user_detail_bundle(db, uid)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb)
            elif sub == "setlim_c" and len(parts) >= 3:
                uid = int(parts[2])
                PENDING_INPUT[chat_id] = {"mode": "user_credit_limit", "target_uid": uid}
                await q.message.reply_text(
                    f"<b>✏️ Send daily credit limit for user <code>{uid}</code> (0 = unlimited):</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
                )

        elif action == "cfg":
            sub = parts[1] if len(parts) > 1 else ""
            if sub == "cancel":
                PENDING_INPUT.pop(chat_id, None)
                await q.message.reply_text("<b>❌ Cancelled.</b>", parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]))
                return
            if not _is_admin(chat_id):
                await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                return

            if sub == "scraper_web":
                PENDING_INPUT.pop(chat_id, None)
                r_h, f_h, kb_sw = _render_scraper_webview_bundle(db)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_sw)
            elif sub == "wv_link":
                PENDING_INPUT[chat_id] = {"mode": "wv_set_link"}
                r_h, f_h, kb_wl = _render_wv_link_editor_bundle(db)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_wl)
            elif sub == "wv_reset":
                _set_webview_url(db, SCRAPERAPI_DASHBOARD_URL)
                PENDING_INPUT.pop(chat_id, None)
                r_h, f_h, kb_sw = _render_scraper_webview_bundle(db)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_sw)
            elif sub == "wv_clr_bm":
                set_setting(db, "scraper_webview_bookmarks_json", "[]")
                PENDING_INPUT[chat_id] = {"mode": "wv_set_link"}
                r_h, f_h, kb_wl = _render_wv_link_editor_bundle(db)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_wl)
            elif sub == "api_done":
                PENDING_INPUT.pop(chat_id, None)
                r_h, f_h, kb_am = await _render_api_manager_bundle(db)
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_am)
            elif sub == "api_menu":
                frames = [
                    "<b>🚀 ▰▱▱▱▱ Connecting to ScraperAPI...</b>",
                    "<b>🚀 ▰▰▰▱▱ Checking live key balances...</b>",
                    "<b>🚀 ▰▰▰▰▱ Building Credit Pool table...</b>",
                ]
                if not getattr(q.message, "photo", None):
                    wait = q.message
                    try:
                        await wait.edit_text(frames[0], parse_mode=ParseMode.HTML)
                    except Exception:
                        pass
                    _cleanup_ui_bg(context.bot, chat_id, keep_msg_id=wait.message_id)
                else:
                    _cleanup_ui_bg(context.bot, chat_id)
                    wait = await context.bot.send_message(chat_id, frames[0], parse_mode=ParseMode.HTML)
                    _track_ui_msg(chat_id, wait.message_id)
                rich_h, fb_h, kb = await _run_with_spinner(context.bot, chat_id, wait, frames, _render_api_manager_bundle(db))
                await _edit_rich_html(wait, rich_h, fb_h, kb)
            elif sub == "api_add":
                PENDING_INPUT[chat_id] = {"mode": "scraperapi_add"}
                active_u = _get_webview_url(db)
                await q.message.reply_text(
                    f"<b>🚀 Rapid-Add API Keys Mode ON (max {MAX_API_KEYS}):</b>\n"
                    "<b>Send keys one by one (or multiple lines) — every key auto-saves until you tap ✅ Done.</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([
                        [styled_btn("🌐 Open WebView", web_app_url=active_u, style="success")],
                        [styled_btn("✅ Done", callback_data="cfg:api_done", style="primary"),
                         styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")],
                    ]),
                )
            elif sub == "api_del":
                idx = int(parts[2])
                removed = _remove_scraperapi_key(db, idx)
                text, kb = await _render_api_manager(db)
                prefix = f"<b>🗑️ Removed Key #{idx + 1} (<code>{html.escape(mask_api_key(removed or ''))}</code>)</b>\n\n" if removed else ""
                await _edit_card(q.message, prefix + text, kb)
            elif sub == "api_prune_expired":
                keys_now = _get_scraperapi_keys(db)
                if not keys_now:
                    text, kb = await _render_api_manager(db)
                    await _edit_card(q.message, "<b>ℹ️ No API keys to check.</b>\n\n" + text, kb)
                else:
                    details = await check_all_scraperapi_credits(keys_now)
                    active_keys = []
                    removed_cnt = 0
                    for k_str, d_info in zip(keys_now, details):
                        if bool(d_info.get("ok") and int(d_info.get("remaining") or 0) > 0):
                            active_keys.append(k_str)
                        else:
                            removed_cnt += 1
                    if removed_cnt > 0:
                        _save_scraperapi_keys(db, active_keys)
                        prefix_m = f"<b>🧹 Removed {removed_cnt} expired/dead key{'s' if removed_cnt != 1 else ''}! ({len(active_keys)} active kept)</b>\n\n"
                    else:
                        prefix_m = f"<b>✅ All {len(active_keys)} key{'s are' if len(active_keys) != 1 else ' is'} active — no expired keys found.</b>\n\n"
                    rich_h, fb_h, kb = await _render_api_manager_bundle(db)
                    if rich_h:
                        rich_h = f"<p>{prefix_m.strip()}</p>" + rich_h
                    await _edit_rich_html(q.message, rich_h, prefix_m + fb_h, kb)
            elif sub == "px_menu":
                rich_h, fb_h, kb = _render_proxy_manager_bundle(db, 0)
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)
            elif sub == "px_pg":
                pg = int(parts[2]) if len(parts) > 2 else 0
                rich_h, fb_h, kb = _render_proxy_manager_bundle(db, pg)
                await _edit_rich_html(q.message, rich_h, fb_h, kb)
            elif sub == "px_add":
                PENDING_INPUT[chat_id] = {"mode": "proxy_add"}
                await q.message.reply_text(
                    f"<b>🌐 Paste proxies (one per line · max {MAX_PROXIES}):\n"
                    "Format: <code>ip:port:user:pass</code> or <code>http://user:pass@ip:port</code></b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
                )
            elif sub == "px_test":
                pxs = _get_proxies(db)
                if not pxs:
                    await q.message.reply_text("<b>🌐 Add proxies first.</b>", parse_mode=ParseMode.HTML)
                else:
                    _px_frames = [
                        f"<b>🧪 ▰▱▱▱▱ Testing {len(pxs)} proxies on Ajio...</b>",
                        f"<b>🧪 ▰▰▱▱▱ Checking response speed &amp; blocks...</b>",
                        f"<b>🧪 ▰▰▰▱▱ Filtering working IPs...</b>",
                        f"<b>🧪 ▰▰▰▰▱ Compiling Proxy Health report...</b>",
                    ]
                    wait = q.message if not getattr(q.message, "photo", None) else await q.message.reply_text(_px_frames[0], parse_mode=ParseMode.HTML)
                    if wait is q.message:
                        try:
                            await wait.edit_text(_px_frames[0], parse_mode=ParseMode.HTML)
                        except Exception:
                            pass
                    results = await _run_with_spinner(context.bot, chat_id, wait, _px_frames, test_all_proxies_ajio(pxs, concurrency=10))
                    for r in results:
                        LAST_PROXY_RESULTS[r["proxy"]] = r
                    work = sum(1 for r in results if r["ok"])
                    rich_h, fb_h, kb = _render_proxy_manager_bundle(db, 0)
                    hdr_r = f"<p><b>🧪 Proxy Test Complete! Working: {work} / {len(results)}</b></p>"
                    hdr_f = f"<b>🧪 Proxy Test Complete! Working: {work} / {len(results)}</b>\n\n"
                    await _edit_rich_html(wait, hdr_r + rich_h, hdr_f + fb_h, kb)
            elif sub == "px_del":
                idx = int(parts[2])
                rem = _remove_proxy(db, idx)
                rich_h, fb_h, kb = _render_proxy_manager_bundle(db, 0)
                lbl = mask_proxy_label(rem) if rem else ""
                hdr_r = f"<p><b>🗑️ Removed Proxy: {html.escape(lbl)}</b></p>" if lbl else ""
                hdr_f = f"<b>🗑️ Removed Proxy: <code>{html.escape(lbl)}</code></b>\n\n" if lbl else ""
                await _edit_rich_html(q.message, hdr_r + rich_h, hdr_f + fb_h, kb)
            elif sub == "px_prune":
                pxs = _get_proxies(db)
                kept = [p for p in pxs if LAST_PROXY_RESULTS.get(p, {}).get("ok") is True or p not in LAST_PROXY_RESULTS]
                removed_n = len(pxs) - len(kept)
                _save_proxies(db, kept)
                rich_h, fb_h, kb = _render_proxy_manager_bundle(db, 0)
                hdr_r = f"<p><b>🧹 Removed {removed_n} dead proxy(s).</b></p>"
                hdr_f = f"<b>🧹 Removed {removed_n} dead proxy(s).</b>\n\n"
                await _edit_rich_html(q.message, hdr_r + rich_h, hdr_f + fb_h, kb)
            elif sub == "px_clear":
                cnt = _clear_proxies(db)
                rich_h, fb_h, kb = _render_proxy_manager_bundle(db, 0)
                await _edit_rich_html(q.message, f"<p><b>🧹 All {cnt} proxies removed!</b></p>" + rich_h, f"<b>🧹 All {cnt} proxies removed!</b>\n\n" + fb_h, kb)
            elif sub == "cookie_menu":
                text, kb = _render_cookie_manager()
                await _send_ui_text(context.bot, chat_id, text, reply_markup=kb)
            elif sub == "cookie_add":
                await q.message.reply_text(
                    "<b>🍪 Send your Ajio <code>.json</code> cookie file in chat to save permanently.</b>",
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
            elif sub == "logos":
                logos = _get_store_logos(db)
                t_rows = ["<tr><th><b>Store</b></th><th><b>Logo Status</b></th></tr>"]
                for st_key in ("ajio", "amazon", "flipkart", "myntra"):
                    pm = get_platform_meta(st_key)
                    eid = logos.get(st_key, "")
                    st_val = f"🟢 Custom ({eid[:10]}…)" if eid else f"⚪ Default ({pm['icon']})"
                    t_rows.append(f"<tr><td><b>{pm['name']}</b></td><td><b>{html.escape(str(st_val))}</b></td></tr>")
                rich_l = (
                    "<p><b>🎨 STORE LOGO MANAGER</b></p>"
                    f"<table>{''.join(t_rows)}</table>"
                    "<p><b>Send <code>/setlogo ajio &lt;custom_emoji&gt;</code> in chat to set real brand logos on buttons (requires Telegram Premium on bot owner account).</b></p>"
                )
                fb_l = (
                    "<b>🎨 STORE LOGO MANAGER</b>\n"
                    "<b>Send <code>/setlogo ajio &lt;custom_emoji&gt;</code> (or amazon / flipkart / myntra) to set real brand logos on buttons.</b>"
                )
                l_kb = InlineKeyboardMarkup([
                    [styled_btn("← Settings", callback_data="menu:settings", style="primary"),
                     styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
                ])
                await _navigate_rich(context.bot, chat_id, q.message, rich_l, fb_l, l_kb)
            elif sub == "fees":
                PENDING_INPUT[chat_id] = {"mode": "fees"}
                await q.message.reply_text(
                    "<b>🚚 Send 3 numbers: <code>delivery free_min platform</code>\nExample: <code>49 799 23</code></b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
                )
            elif sub in ("render_health", "render_err"):
                txt, kb = _format_render_health_bot(db, flt="errors" if sub == "render_err" else "all")
                try:
                    await query.edit_message_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)
                except Exception as _re_exc:
                    if "not modified" not in str(_re_exc).lower():
                        await context.bot.send_message(chat_id=chat_id, text=txt, parse_mode=ParseMode.HTML, reply_markup=kb)
            elif sub == "render_txt":
                d = _collect_render_health(db, flt="all", q="")
                bio = io.BytesIO((d.get("raw_text") or "No logs captured yet.").encode("utf-8"))
                bio.name = f"render_logs_deploy_{d['deploy_num']}.txt"
                await context.bot.send_document(
                    chat_id=chat_id,
                    document=bio,
                    caption=f"<b>📄 Render Deploy #{html.escape(str(d['deploy_num']))} Logs ({d.get('total_buffered', 0)} lines · secrets scrubbed)</b>",
                    parse_mode=ParseMode.HTML,
                )
            elif sub == "wv_toggle":
                cur_wv = webapp_app.is_webview_on(db, chat_id)
                webapp_app.set_webview(db, chat_id, not cur_wv)
                if ADMIN_TELEGRAM_ID and ADMIN_TELEGRAM_ID != chat_id:
                    webapp_app.set_webview(db, ADMIN_TELEGRAM_ID, not cur_wv)
                add_activity_log(db, event_type="SETTINGS", status="INFO", details=f"Mini-App {'OFF' if cur_wv else 'ON'}", credits_used=0, chat_id=chat_id)
                rich_h, fb_h, kb = settings_menu_rich_bundle(chat_id)
                await _edit_rich_html(query.message, rich_h, fb_h, reply_markup=kb)
            elif sub == "quiet_toggle":
                new_val = "0" if _is_quiet_hours_enabled(db) else "1"
                set_setting(db, "quiet_hours_enabled", new_val)
                add_activity_log(db, event_type="SETTINGS", status="INFO", details=f"IST Quiet Hours (1–7 AM) {'ENABLED' if new_val == '1' else 'DISABLED'}", credits_used=0, chat_id=chat_id)
                rich_h, fb_h, kb = settings_menu_rich_bundle()
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)
            elif sub == "aff_menu":
                rich_h, fb_h, kb = _render_affiliate_menu_bundle(db)
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)
            elif sub == "aff_toggle":
                new_val = "0" if get_setting_str(db, "aff_enabled", "0") == "1" else "1"
                set_setting(db, "aff_enabled", new_val)
                rich_h, fb_h, kb = _render_affiliate_menu_bundle(db)
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)
            elif sub == "aff_set_amz":
                PENDING_INPUT[chat_id] = {"mode": "aff_set_amz"}
                await q.message.reply_text(
                    "<b>🛒 Send your Amazon Associates Tag</b>\nExample: <code>dmrx-21</code>\n<i>(Send /cancel to abort)</i>",
                    parse_mode=ParseMode.HTML,
                )
            elif sub == "aff_set_fk":
                PENDING_INPUT[chat_id] = {"mode": "aff_set_fk"}
                await q.message.reply_text(
                    "<b>🛍️ Send your Flipkart Affiliate ID</b>\nExample: <code>dmrxaffid</code>\n<i>(Send /cancel to abort)</i>",
                    parse_mode=ParseMode.HTML,
                )
            elif sub == "aff_set_tpl":
                PENDING_INPUT[chat_id] = {"mode": "aff_set_tpl"}
                await q.message.reply_text(
                    "<b>🔗 Send your Ajio / Myntra Redirect Template</b>\nMust start with <code>https://</code> and include <code>{url}</code>.\nExample:\n<code>https://linksredirect.com/?pub_id=12345&amp;url={url}</code>\n<i>(Send /cancel to abort)</i>",
                    parse_mode=ParseMode.HTML,
                )
            elif sub == "aff_clear":
                set_setting(db, "aff_amazon_tag", "")
                set_setting(db, "aff_flipkart_id", "")
                set_setting(db, "aff_custom_tpl", "")
                set_setting(db, "aff_enabled", "0")
                rich_h, fb_h, kb = _render_affiliate_menu_bundle(db)
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)

        elif action == "menu":
            sub = parts[1] if len(parts) > 1 else "home"
            if sub == "home":
                await _send_home_screen(context.bot, chat_id, clean_prev=True)
            elif sub == "add":
                await _edit_card(
                    q.message,
                    "<b>➕ ADD PRODUCT</b>\n<blockquote><b>Paste any Ajio, Amazon, Flipkart, or Myntra product link (or share text). Up to 25 links supported at once.</b></blockquote>",
                    InlineKeyboardMarkup([[styled_btn("⬅️ Back", callback_data="menu:home", style="primary")]]),
                )
            elif sub == "help":
                await _edit_card(
                    q.message,
                    "<b>❓ HOW TO USE DMRX ALERT</b>\n<blockquote><b>"
                    "1. Paste any Ajio, Amazon, Flipkart, or Myntra link.\n"
                    "2. View live price, stock, sizes, colours &amp; coupons.\n"
                    "3. Tap 🔔 Set Alert for instant price-drop or restock alerts."
                    "</b></blockquote>",
                    InlineKeyboardMarkup([[styled_btn("⬅️ Back", callback_data="menu:home", style="primary")]]),
                )
            elif sub == "status":
                if not _is_admin(chat_id):
                    await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                    return
                rich_h, fb_h, kb = _render_status_rich_bundle(chat_id)
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)
            elif sub == "logs":
                if not _is_admin(chat_id):
                    await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                    return
                rich_h, fb_h, kb = _render_logs_rich_bundle("all", 0)
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)
            elif sub == "settings":
                if not _is_admin(chat_id):
                    await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                    return
                rich_h, fb_h, kb = settings_menu_rich_bundle()
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)
            elif sub == "list":
                await _send_watchlist(chat_id, q.message.reply_text, bot=context.bot)
            elif sub == "alerts":
                await _send_alerts(chat_id, q.message.reply_text, bot=context.bot)
            elif sub == "csv":
                await _send_csv_export(chat_id, context.bot)
            elif sub == "latex":
                await _send_latex_export(chat_id, context.bot)
            elif sub == "checknow":
                if not _is_admin(chat_id):
                    await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                    return
                _ck_frames = [
                    "<b>⚡ ▰▱▱▱▱ Connecting to store live...</b>",
                    "<b>⚡ ▰▰▱▱▱ Scraping prices &amp; sizes...</b>",
                    "<b>⚡ ▰▰▰▱▱ Checking coupons &amp; alerts...</b>",
                    "<b>⚡ ▰▰▰▰▱ Finalizing results...</b>",
                ]
                wait = q.message if not getattr(q.message, "photo", None) else await q.message.reply_text(_ck_frames[0], parse_mode=ParseMode.HTML)
                if wait is q.message:
                    try:
                        await wait.edit_text(_ck_frames[0], parse_mode=ParseMode.HTML)
                    except Exception:
                        pass
                cnt = await _run_with_spinner(context.bot, chat_id, wait, _ck_frames, run_scheduled_checks(context, force_all=True))
                await _edit_card(
                    wait,
                    f"<b>✅ Done! {cnt} product(s) refreshed live.</b>",
                    InlineKeyboardMarkup([
                        [styled_btn("📡 Live Status", callback_data="menu:status", style="primary"),
                         styled_btn("📜 Bot Logs", callback_data="menu:logs", style="success")],
                        [styled_btn("🏠 Home", callback_data="menu:home", style="primary")],
                    ]),
                )
            elif sub == "speed":
                if not _is_admin(chat_id):
                    await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                    return
                cur = _get_interval_minutes(db)
                await _send_ui_text(context.bot, chat_id, f"<b>⏱️ Default Auto-Check Speed\nCurrent: Every {cur} min</b>", reply_markup=speed_keyboard(cur))

        elif action == "logs":
            if not _is_admin(chat_id):
                await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                return
            sub = parts[1] if len(parts) > 1 else "all"
            if sub == "noop":
                return
            elif sub == "analyse":
                rk = parts[2] if len(parts) > 2 else "all"
                rich_h, fb_h, kb = _render_logs_analytics_bundle(db, rk)
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)
            elif sub == "clear":
                if not _is_admin(chat_id):
                    await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                    return
                deleted = clear_activity_logs(db)
                rich_h, fb_h, kb = _render_logs_rich_bundle("all", 0)
                await _edit_rich_html(q.message, f"<p><b>🧹 {deleted} log(s) cleared!</b></p>" + rich_h, f"<b>🧹 {deleted} log(s) cleared!</b>\n\n" + fb_h, kb)
            else:
                pg = int(parts[2]) if len(parts) > 2 else 0
                rich_h, fb_h, kb = _render_logs_rich_bundle(sub, pg)
                await _edit_rich_html(q.message, rich_h, fb_h, kb)

        elif action == "logs_dl":
            if not _is_admin(chat_id):
                await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                return
            rng = parts[1] if len(parts) > 1 else "menu"
            now_utc = datetime.now(timezone.utc)
            now_ist = now_utc.astimezone(IST)
            if rng == "menu":
                kb_dl = InlineKeyboardMarkup([
                    [styled_btn("📄 Today (IST)", callback_data="logs_dl:today", style="success"),
                     styled_btn("📄 Last 24 Hours", callback_data="logs_dl:24h", style="success")],
                    [styled_btn("📄 Last 7 Days", callback_data="logs_dl:7d", style="primary"),
                     styled_btn("📄 Last 30 Days", callback_data="logs_dl:30d", style="primary")],
                    [styled_btn("📄 All Saved Logs", callback_data="logs_dl:all", style="primary")],
                    [styled_btn("📅 Custom Date Range", callback_data="logs_dl:custom", style="primary")],
                    [styled_btn("⬅️ Back to Logs", callback_data="logs:all:0", style="primary")],
                ])
                await _edit_card(
                    q.message,
                    "<b>📥 DOWNLOAD BOT LOGS (.TXT)</b>\n"
                    "<blockquote><b>Choose how far back you want to download logs, or pick a Custom Date Range (any date / from–to).</b></blockquote>",
                    kb_dl,
                )
            elif rng == "today":
                st = now_ist.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
                await _send_logs_txt_export(chat_id, context.bot, st, now_utc, f"today_{now_ist.strftime('%Y-%m-%d')}")
            elif rng == "24h":
                await _send_logs_txt_export(chat_id, context.bot, now_utc - timedelta(hours=24), now_utc, "last_24h")
            elif rng == "7d":
                await _send_logs_txt_export(chat_id, context.bot, now_utc - timedelta(days=7), now_utc, "last_7d")
            elif rng == "30d":
                await _send_logs_txt_export(chat_id, context.bot, now_utc - timedelta(days=30), now_utc, "last_30d")
            elif rng == "all":
                await _send_logs_txt_export(chat_id, context.bot, None, None, "all_saved")
            elif rng == "custom":
                PENDING_INPUT[chat_id] = {"mode": "logs_dl_range"}
                await q.message.reply_text(
                    "<b>📅 CUSTOM LOGS DATE RANGE (.TXT)</b>\n"
                    "<blockquote><b>Send a single date or from–to range (IST):\n"
                    "• Single day: <code>2026-12-14</code>\n"
                    "• Range: <code>2026-12-10 to 2026-12-14</code></b></blockquote>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
                )

        elif action == "speed":
            if not _is_admin(chat_id):
                await q.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
                return
            if parts[1] == "custom":
                PENDING_INPUT[chat_id] = {"mode": "custom_speed"}
                await q.message.reply_text(
                    "<b>⏱️ Enter custom interval in minutes (e.g. <code>2</code>, <code>10</code>, <code>45</code>):</b>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Cancel", callback_data="cfg:cancel", style="danger")]]),
                )
            else:
                mins = max(1, int(parts[1]))
                set_setting(db, "check_interval_minutes", str(mins))
                await _edit_card(q.message, f"<b>✅ Default Check Speed Updated: Every {mins} min!</b>", speed_keyboard(mins))

        elif action == "noop":
            return

        elif action == "store":
            plat = (parts[1] if len(parts) > 1 else "all").lower()
            rich_w, fb_w, kb_w = _render_watchlist_bundle(db, chat_id, store=plat, page=0)
            await _navigate_rich(context.bot, chat_id, q.message, rich_w, fb_w, kb_w)

        elif action == "wl_pg":
            st_f = (parts[1] if len(parts) > 1 else "all").lower()
            pg_n = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            rich_w, fb_w, kb_w = _render_watchlist_bundle(db, chat_id, store=st_f, page=pg_n)
            await _navigate_rich(context.bot, chat_id, q.message, rich_w, fb_w, kb_w)

        elif action == "al_pg":
            st_f = (parts[1] if len(parts) > 1 else "all").lower()
            pg_n = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            rich_a, fb_a, kb_a = _render_alerts_bundle(db, chat_id, store=st_f, page=pg_n)
            await _navigate_rich(context.bot, chat_id, q.message, rich_a, fb_a, kb_a)

        elif action == "al_bulk":
            op = (parts[1] if len(parts) > 1 else "pause").lower()
            st_f = (parts[2] if len(parts) > 2 else "all").lower()
            pg_n = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            q_al = db.query(Alert).filter(Alert.chat_id == chat_id).all()
            targets = q_al if st_f == "all" else [
                a for a in q_al if ((getattr(a.product, "platform", "ajio") if a.product else "ajio") or "ajio").lower() == st_f
            ]
            new_state = (op == "resume")
            for a in targets:
                a.is_active = new_state
                if new_state:
                    a.snoozed_until = None
            db.commit()
            add_activity_log(db, event_type="ALERT_BULK", status="INFO", details=f"{'▶️ Resumed' if new_state else '⏸️ Paused'} {len(targets)} alert(s) [{st_f.upper()}]", credits_used=0, chat_id=chat_id)
            rich_a, fb_a, kb_a = _render_alerts_bundle(db, chat_id, store=st_f, page=pg_n)
            await _navigate_rich(context.bot, chat_id, q.message, rich_a, fb_a, kb_a)

        elif action == "exp":
            if not _is_admin(chat_id):
                await q.answer("Owner only feature.", show_alert=True)
                return
            sub = parts[1] if len(parts) > 1 else "home"
            if sub == "home":
                PENDING_INPUT.pop(chat_id, None)
                r_h, f_h, kb_e = _render_exp_home_bundle()
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_e)
            elif sub == "store":
                st_name = parts[2] if len(parts) > 2 else "ajio"
                PENDING_INPUT[chat_id] = {"mode": "exp_query", "store": st_name}
                r_h = (
                    "<p><b>🔍 AJIO LIVE SEARCH  ·  STEP 1/3</b></p>"
                    "<p><b>Type the product keyword you want to search on Ajio.</b></p>"
                    "<p><b>Example: <code>PERFORMAX jacket for men</code></b></p>"
                )
                f_h = (
                    "<b>🔍 AJIO LIVE SEARCH  ·  STEP 1/3</b>\n\n"
                    "<b>Type the product keyword you want to search on Ajio.</b>\n"
                    "<b>Example: <code>PERFORMAX jacket for men</code></b>"
                )
                kb_q = InlineKeyboardMarkup([
                    [styled_btn("← Back", callback_data="exp:home", style="primary"),
                     styled_btn("✕ Cancel", callback_data="cfg:cancel", style="danger")],
                ])
                await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_q)
            elif sub == "pr":
                st_obj = PENDING_INPUT.get(chat_id) or {}
                q_str = st_obj.get("query") or (EXP_SEARCH_CACHE.get(chat_id) or {}).get("query") or ""
                if not q_str:
                    r_h, f_h, kb_e = _render_exp_home_bundle()
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_e)
                else:
                    lo = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
                    hi = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
                    PENDING_INPUT[chat_id] = {"mode": "exp_size", "store": "ajio", "query": q_str, "min_p": lo, "max_p": hi, "selected_sizes": []}
                    r_h, f_h, kb_sz = _render_exp_size_bundle(q_str, lo, hi, [])
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_sz)
            elif sub == "sztog":
                st_obj = PENDING_INPUT.get(chat_id) or {}
                cache_prev = EXP_SEARCH_CACHE.get(chat_id) or {}
                q_str = st_obj.get("query") or cache_prev.get("query") or ""
                lo = int(st_obj.get("min_p") if "min_p" in st_obj else (cache_prev.get("min_p") or 0))
                hi = int(st_obj.get("max_p") if "max_p" in st_obj else (cache_prev.get("max_p") or 0))
                tok = (parts[2] if len(parts) > 2 else "").strip().upper()
                if q_str and tok:
                    cur_sel = list(st_obj.get("selected_sizes") or [])
                    if tok in cur_sel:
                        cur_sel.remove(tok)
                    else:
                        cur_sel.append(tok)
                    st_obj.update({"mode": "exp_size", "store": "ajio", "query": q_str, "min_p": lo, "max_p": hi, "selected_sizes": cur_sel})
                    PENDING_INPUT[chat_id] = st_obj
                    r_h, f_h, kb_sz = _render_exp_size_bundle(q_str, lo, hi, cur_sel, size_cat_override=st_obj.get("size_cat", ""))
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_sz)
            elif sub == "szclr":
                st_obj = PENDING_INPUT.get(chat_id) or {}
                q_str = st_obj.get("query") or (EXP_SEARCH_CACHE.get(chat_id) or {}).get("query") or ""
                lo = int(st_obj.get("min_p") or 0)
                hi = int(st_obj.get("max_p") or 0)
                if q_str:
                    st_obj["selected_sizes"] = []
                    PENDING_INPUT[chat_id] = st_obj
                    r_h, f_h, kb_sz = _render_exp_size_bundle(q_str, lo, hi, [], size_cat_override=st_obj.get("size_cat", ""))
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_sz)
            elif sub == "szcat":
                st_obj = PENDING_INPUT.get(chat_id) or {}
                cache_prev = EXP_SEARCH_CACHE.get(chat_id) or {}
                q_str = st_obj.get("query") or cache_prev.get("query") or ""
                cur_cat = st_obj.get("size_cat") or _detect_exp_size_category(q_str)
                if q_str:
                    r_h, f_h, kb_c = _render_exp_size_cat_picker_bundle(q_str, cur_cat)
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_c)
            elif sub in ("szcatset", "szcatback"):
                st_obj = PENDING_INPUT.get(chat_id) or {}
                cache_prev = EXP_SEARCH_CACHE.get(chat_id) or {}
                q_str = st_obj.get("query") or cache_prev.get("query") or ""
                lo = int(st_obj.get("min_p") if "min_p" in st_obj else (cache_prev.get("min_p") or 0))
                hi = int(st_obj.get("max_p") if "max_p" in st_obj else (cache_prev.get("max_p") or 0))
                if sub == "szcatset" and len(parts) > 2 and parts[2] in EXP_SIZE_CATEGORIES:
                    st_obj["size_cat"] = parts[2]
                    st_obj["selected_sizes"] = []
                if q_str:
                    st_obj.update({"mode": "exp_size", "store": "ajio", "query": q_str, "min_p": lo, "max_p": hi})
                    PENDING_INPUT[chat_id] = st_obj
                    r_h, f_h, kb_sz = _render_exp_size_bundle(q_str, lo, hi, st_obj.get("selected_sizes") or [], size_cat_override=st_obj.get("size_cat", ""))
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_sz)
            elif sub == "more":
                cache_obj = EXP_SEARCH_CACHE.get(chat_id)
                if cache_obj and cache_obj.get("has_more"):
                    nxt_pg = int(cache_obj.get("next_page") or 1)
                    try:
                        keys = _get_scraperapi_keys(db)
                        proxies = _get_proxies(db)
                        t_m0 = time.monotonic()
                        res_m = await asyncio.wait_for(
                            search_ajio_products(
                                **{
                                    k: v for k, v in dict(
                                        query=str(cache_obj.get("query") or ""),
                                        min_price=int(cache_obj.get("min_p") or 0),
                                        max_price=int(cache_obj.get("max_p") or 0),
                                        page_size=45,
                                        scraperapi_keys=keys,
                                        proxies=proxies,
                                        start_page=nxt_pg,
                                        max_pages=2,
                                    ).items()
                                    if k in inspect.signature(search_ajio_products).parameters
                                }
                            ),
                            timeout=35.0,
                        )
                        existing_skus = {str(x.get("sku") or "") for x in (cache_obj.get("all_items") or [])}
                        added = 0
                        for it in (res_m.get("items") or []):
                            sk = str(it.get("sku") or "")
                            if sk and sk not in existing_skus:
                                existing_skus.add(sk)
                                cache_obj["all_items"].append(it)
                                added += 1
                        cache_obj["total_scanned"] = int(cache_obj.get("total_scanned") or 0) + int(res_m.get("total_scanned") or 0)
                        cache_obj["total_on_ajio"] = max(int(cache_obj.get("total_on_ajio") or 0), int(res_m.get("total_on_ajio") or 0))
                        cache_obj["next_page"] = int(res_m.get("next_page") or (nxt_pg + 2))
                        cache_obj["has_more"] = bool(res_m.get("has_more"))
                        cache_obj["elapsed_sec"] = round(time.monotonic() - t_m0, 1)
                        # Rebuild brand list from merged items
                        _bc: Dict[str, int] = {}
                        for _it in cache_obj["all_items"]:
                            _bn = str(_it.get("brand") or "").strip()
                            if _bn and _bn.lower() != "ajio":
                                _bc[_bn] = _bc.get(_bn, 0) + 1
                        cache_obj["brands"] = [{"name": k, "count": v, "in_results": True} for k, v in sorted(_bc.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:22]]
                        if int(res_m.get("credits_used") or 0) > 0:
                            record_user_credits(db, chat_id, int(res_m["credits_used"]), _ist_today_str())
                        r_h, f_h, kb_s = _render_exp_summary_bundle(cache_obj)
                        await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_s)
                    except Exception as exc_m:
                        logger.warning("Ajio Load More failed: %s", exc_m)
                        await q.answer(f"Load more failed: {str(exc_m)[:80]}", show_alert=True)
            elif sub in ("sz", "szgo"):
                st_obj = PENDING_INPUT.pop(chat_id, None) or {}
                cache_prev = EXP_SEARCH_CACHE.get(chat_id) or {}
                q_str = st_obj.get("query") or cache_prev.get("query") or ""
                lo = int(st_obj.get("min_p") if "min_p" in st_obj else (cache_prev.get("min_p") or 0))
                hi = int(st_obj.get("max_p") if "max_p" in st_obj else (cache_prev.get("max_p") or 0))
                if sub == "szgo":
                    sz_f = ", ".join(st_obj.get("selected_sizes") or [])
                else:
                    raw_sz = parts[2] if len(parts) > 2 else "ANY"
                    sz_f = "" if raw_sz.upper() == "ANY" else _parse_size_filter_input(raw_sz)
                if not q_str:
                    r_h, f_h, kb_e = _render_exp_home_bundle()
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_e)
                elif cache_prev and cache_prev.get("query") == q_str and int(cache_prev.get("min_p") or 0) == lo and int(cache_prev.get("max_p") or 0) == hi and cache_prev.get("all_items") and st_obj.get("from_resize"):
                    cache_prev["size_filter"] = sz_f
                    r_h, f_h, kb_s = _render_exp_summary_bundle(cache_prev)
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_s)
                else:
                    sz_tag = f" (Size {html.escape(sz_f)})" if sz_f else ""
                    s_msg = await q.message.reply_text(
                        f"<b>⚡ ▰▱▱▱▱ 20% · Searching Ajio for {html.escape(q_str[:32])}{sz_tag}…</b>",
                        parse_mode=ParseMode.HTML,
                    )
                    _t = asyncio.create_task(_run_exp_ajio_search(context.bot, chat_id, q_str, lo, hi, s_msg, size_filter=sz_f))
                    _BG_SCRAPE_TASKS.add(_t)
                    _t.add_done_callback(_BG_SCRAPE_TASKS.discard)
            elif sub == "resize":
                cache_prev = EXP_SEARCH_CACHE.get(chat_id) or {}
                q_str = cache_prev.get("query") or ""
                if q_str:
                    lo = int(cache_prev.get("min_p") or 0)
                    hi = int(cache_prev.get("max_p") or 0)
                    prev_sel = [s.strip().upper() for s in str(cache_prev.get("size_filter") or "").split(",") if s.strip()]
                    PENDING_INPUT[chat_id] = {"mode": "exp_size", "store": "ajio", "query": q_str, "min_p": lo, "max_p": hi, "selected_sizes": prev_sel, "from_resize": True}
                    r_h, f_h, kb_sz = _render_exp_size_bundle(q_str, lo, hi, prev_sel)
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_sz)
                else:
                    r_h, f_h, kb_e = _render_exp_home_bundle()
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_e)
            elif sub == "reprice":
                st_prev = PENDING_INPUT.get(chat_id) or {}
                q_str = st_prev.get("query") or (EXP_SEARCH_CACHE.get(chat_id) or {}).get("query") or ""
                if q_str:
                    PENDING_INPUT[chat_id] = {"mode": "exp_price", "store": "ajio", "query": q_str}
                    r_h, f_h, kb_p = _render_exp_price_bundle(q_str)
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_p)
                else:
                    r_h, f_h, kb_e = _render_exp_home_bundle()
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_e)
            elif sub == "brands":
                cache_obj = EXP_SEARCH_CACHE.get(chat_id)
                if cache_obj and cache_obj.get("brands"):
                    r_h, f_h, kb_b = _render_exp_brand_picker_bundle(cache_obj)
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_b)
                else:
                    await q.answer("No brands found for this search.", show_alert=True)
            elif sub == "btog":
                cache_obj = EXP_SEARCH_CACHE.get(chat_id)
                b_idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
                if cache_obj and 0 <= b_idx < len(cache_obj.get("brands") or []):
                    bname = str(cache_obj["brands"][b_idx].get("name") or "")
                    sel_b = list(cache_obj.get("selected_brands") or [])
                    if any(x.lower() == bname.lower() for x in sel_b):
                        sel_b = [x for x in sel_b if x.lower() != bname.lower()]
                    else:
                        sel_b.append(bname)
                    cache_obj["selected_brands"] = sel_b
                    r_h, f_h, kb_b = _render_exp_brand_picker_bundle(cache_obj)
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_b)
            elif sub == "bclr":
                cache_obj = EXP_SEARCH_CACHE.get(chat_id)
                if cache_obj:
                    cache_obj["selected_brands"] = []
                    r_h, f_h, kb_s = _render_exp_summary_bundle(cache_obj)
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_s)
            elif sub == "bapply":
                cache_obj = EXP_SEARCH_CACHE.get(chat_id)
                if cache_obj:
                    r_h, f_h, kb_s = _render_exp_summary_bundle(cache_obj)
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_s)
            elif sub == "cpnonly":
                cache_obj = EXP_SEARCH_CACHE.get(chat_id)
                if cache_obj:
                    cache_obj["coupon_only"] = not bool(cache_obj.get("coupon_only"))
                    r_h, f_h, kb_s = _render_exp_summary_bundle(cache_obj)
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_s)
            elif sub == "stop":
                EXP_STOP_FLAGS[chat_id] = True
                await q.answer("Stopping stream…")
            elif sub == "sort":
                cache_obj = EXP_SEARCH_CACHE.get(chat_id)
                if cache_obj and cache_obj.get("all_items"):
                    sm = parts[2] if len(parts) > 2 else "prce-asc"
                    cache_obj["sort_mode"] = sm
                    r_h, f_h, kb_s = _render_exp_summary_bundle(cache_obj)
                    await _navigate_rich(context.bot, chat_id, q.message, r_h, f_h, kb_s)
            elif sub == "track":
                cache_obj = EXP_SEARCH_CACHE.get(chat_id) or {}
                items = cache_obj.get("items") or []
                idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
                if 0 <= idx < len(items):
                    it = items[idx]
                    await q.answer("Adding to Watchlist…")
                    async def _bg_qtrack(target_url: str, brand_lbl: str):
                        tdb = SessionLocal()
                        try:
                            p_obj = await upsert_and_scrape_product(tdb, target_url, chat_id=chat_id, trigger="EXP_TRACK")
                            await context.bot.send_message(
                                chat_id=chat_id,
                                text=f"<b>✅ Added to Watchlist: {html.escape(p_obj.brand)} — {html.escape(p_obj.title[:50])} (₹{p_obj.current_price:,})</b>",
                                parse_mode=ParseMode.HTML,
                                reply_markup=InlineKeyboardMarkup([[
                                    styled_btn("🔔 Set Alert", callback_data=f"al_start:{p_obj.id}", style="success"),
                                    styled_btn("📦 Watchlist", callback_data="menu:list", style="primary"),
                                ]]),
                            )
                        except Exception as exc_t:
                            await context.bot.send_message(
                                chat_id=chat_id,
                                text=f"<b>❌ Quick Track failed ({html.escape(brand_lbl)}): {html.escape(str(exc_t)[:140])}</b>",
                                parse_mode=ParseMode.HTML,
                            )
                        finally:
                            tdb.close()
                    _t = asyncio.create_task(_bg_qtrack(it["url"], it.get("brand", "Ajio")))
                    _BG_SCRAPE_TASKS.add(_t)
                    _t.add_done_callback(_BG_SCRAPE_TASKS.discard)
                else:
                    await q.answer("Search expired — run a new search.", show_alert=True)
            elif sub == "show":
                cache_obj = EXP_SEARCH_CACHE.get(chat_id)
                if not cache_obj or not cache_obj.get("items"):
                    await q.answer("Search expired — run a new search.", show_alert=True)
                else:
                    cnt = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 5
                    st_i = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
                    _t = asyncio.create_task(_send_exp_product_batch(context.bot, chat_id, cache_obj, st_i, cnt))
                    _BG_SCRAPE_TASKS.add(_t)
                    _t.add_done_callback(_BG_SCRAPE_TASKS.discard)
            elif sub == "insp":
                cache_obj = EXP_SEARCH_CACHE.get(chat_id) or {}
                items = cache_obj.get("items") or []
                idx = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
                if 0 <= idx < len(items):
                    it = items[idx]
                    wait_m = await q.message.reply_text(
                        f"<b>⚡ Inspecting {html.escape(it['brand'])} live (sizes, coupons &amp; colours)…</b>",
                        parse_mode=ParseMode.HTML,
                    )
                    async def _bg_insp(target_url: str, wm):
                        t0_i = time.monotonic()
                        idb = SessionLocal()
                        try:
                            p_obj = await upsert_and_scrape_product(idb, target_url, chat_id=chat_id, trigger="EXP_INSPECT")
                            sel = SELECTED_COUPON.get((chat_id, p_obj.id), "")
                            await _send_product_card(
                                context.bot, chat_id, p_obj, idb,
                                selected_coupon=sel, delete_msg=wm, keep_prev=True,
                                scrape_sec=round(time.monotonic() - t0_i, 1),
                            )
                        except Exception as exc_i:
                            await _edit_card(wm, f"<b>❌ Inspect failed: {html.escape(str(exc_i)[:180])}</b>")
                        finally:
                            idb.close()
                    _t = asyncio.create_task(_bg_insp(it["url"], wait_m))
                    _BG_SCRAPE_TASKS.add(_t)
                    _t.add_done_callback(_BG_SCRAPE_TASKS.discard)
                else:
                    await q.answer("Search expired — run a new search.", show_alert=True)

        elif action == "cmp":
            pid = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            p = db.query(Product).filter(Product.id == pid).first()
            if not p:
                await q.answer("Product not found.", show_alert=True)
            else:
                cur_plat = getattr(p, "platform", "") or detect_platform(p.url) or "ajio"
                cur_brand = p.brand or ""
                cur_title = p.title or ""
                cur_price = int(p.current_price or 0)
                cur_url = p.url
                wait_m = await q.message.reply_text(
                    f"<b>⚖️ Comparing {html.escape(cur_brand)} across Ajio, Myntra, Flipkart &amp; Amazon…</b>",
                    parse_mode=ParseMode.HTML,
                )
                async def _bg_cmp(p_id: int, brand_s: str, title_s: str, plat_s: str, price_i: int, url_s: str, wm):
                    cdb = SessionLocal()
                    try:
                        keys_c = _get_scraperapi_keys(cdb)
                        pxs_c = _get_proxies(cdb)
                    finally:
                        cdb.close()
                    try:
                        res = await compare_product_across_stores(
                            brand=brand_s,
                            title=title_s,
                            current_platform=plat_s,
                            current_price=price_i,
                            current_url=url_s,
                            scraperapi_keys=keys_c,
                            proxies=pxs_c,
                        )
                        rows_html = []
                        fb_lines = []
                        btn_links = []
                        cheapest = res.get("cheapest")
                        cheap_plat = cheapest["platform"] if cheapest else ""
                        for r_item in res.get("results") or []:
                            st_nm = r_item["store"]
                            if r_item["found"] and r_item["price"] > 0:
                                badge = " 🏆" if r_item["platform"] == cheap_plat else (" (Here)" if r_item.get("is_current") else "")
                                pr_s = f"₹{r_item['price']:,}{badge}"
                                rows_html.append(f"<tr><td><b>{html.escape(st_nm)}</b></td><td><b>{pr_s}</b></td><td><b>Matched ✅</b></td></tr>")
                                fb_lines.append(f"<b>• {html.escape(st_nm)}: {pr_s}</b>")
                                btn_links.append(styled_btn(f"🛒 {st_nm} · ₹{r_item['price']:,}", url=r_item["url"], style="success" if r_item["platform"] == cheap_plat else "primary"))
                            else:
                                rows_html.append(f"<tr><td><b>{html.escape(st_nm)}</b></td><td><b>—</b></td><td><b>Check Link</b></td></tr>")
                                fb_lines.append(f"<b>• {html.escape(st_nm)}: No exact match</b>")
                                if r_item.get("url"):
                                    btn_links.append(styled_btn(f"🔍 Search {st_nm}", url=r_item["url"], style="primary"))

                        sav = int(res.get("savings_vs_current") or 0)
                        verdict = (
                            f"🔥 Cheapest on {cheapest['store']} (Save ₹{sav:,}!)"
                            if (cheapest and sav > 0)
                            else (f"✅ Best price is already on {cheapest['store']} (₹{cheapest['price']:,})" if cheapest else "Checked all 4 stores.")
                        )
                        rich_c = (
                            "<p><b>⚖️ CROSS-STORE PRICE COMPARE</b></p>"
                            f"<p><b>{html.escape(brand_s)} — {html.escape(title_s[:52])}</b></p>"
                            "<table>"
                            "<tr><th><b>Store</b></th><th><b>Price</b></th><th><b>Status</b></th></tr>"
                            + "".join(rows_html) +
                            "</table>"
                            f"<p><b>{html.escape(verdict)} · ⚡ {res.get('elapsed_sec', 0):.1f}s</b></p>"
                        )
                        fb_c = (
                            "<b>⚖️ CROSS-STORE PRICE COMPARE</b>\n"
                            f"<b>{html.escape(brand_s)} — {html.escape(title_s[:52])}</b>\n\n"
                            "<blockquote>" + "\n".join(fb_lines) + "</blockquote>\n\n"
                            f"<b>{html.escape(verdict)} · ⚡ {res.get('elapsed_sec', 0):.1f}s</b>"
                        )
                        kb_rows = [btn_links[i:i+2] for i in range(0, len(btn_links), 2)]
                        kb_rows.append([
                            styled_btn("← Back to Product", callback_data=f"open:{p_id}", style="primary"),
                            styled_btn("🏠 Home", callback_data="menu:home", style="primary"),
                        ])
                        await _edit_rich_html(wm, rich_c, fb_c, InlineKeyboardMarkup(kb_rows))
                    except Exception as exc_c:
                        await _edit_card(wm, f"<b>❌ Store comparison failed: {html.escape(str(exc_c)[:160])}</b>")
                _t = asyncio.create_task(_bg_cmp(p.id, cur_brand, cur_title, cur_plat, cur_price, cur_url, wait_m))
                _BG_SCRAPE_TASKS.add(_t)
                _t.add_done_callback(_BG_SCRAPE_TASKS.discard)

        elif action == "open":
            p = db.query(Product).filter(Product.id == int(parts[1])).first()
            if p:
                sel = SELECTED_COUPON.get((chat_id, p.id), "")
                await _send_product_card(context.bot, chat_id, p, db, selected_coupon=sel)
            else:
                await q.message.reply_text("<b>⚠️ Product not found. Paste the link again.</b>", parse_mode=ParseMode.HTML)

        elif action == "refresh":
            _ok_cr, _u_cr, _l_cr = check_user_credit_limit(db, chat_id, _is_admin(chat_id), _ist_today_str())
            if not _ok_cr:
                await q.answer(f"⛔ Daily limit reached ({_u_cr}/{_l_cr}).", show_alert=True)
                return
            p = db.query(Product).filter(Product.id == int(parts[1])).first()
            if p:
                _rf_frames = [
                    f"<b>↻ ▰▱▱▱▱ Refreshing live from {get_platform_meta(getattr(p, 'platform', '') or detect_platform(p.url) or 'ajio')['name']}...</b>",
                    "<b>↻ ▰▰▰▱▱ Checking latest price &amp; stock...</b>",
                    "<b>↻ ▰▰▰▰▱ Updating Order Bill...</b>",
                ]
                p = await _run_with_spinner(context.bot, chat_id, q.message if not getattr(q.message, "photo", None) else None, _rf_frames, upsert_and_scrape_product(db, p.url, chat_id=chat_id, trigger="REFRESH", product_id=p.id))
                sel = SELECTED_COUPON.get((chat_id, p.id), "")
                al = _get_user_alert(db, chat_id, p.id)
                _rc = json.loads(p.coupons_json or "[]")
                _rd, _rfm, _rp = _plat_fees(db, getattr(p, "platform", ""), getattr(p, "url", ""))
                _rb = calculate_final_bill(p.current_price, _rc, _rd, _rfm, _rp, selected_coupon=sel)
                _rcode = _rb.get("best_coupon_code", "") if _rb.get("best_coupon_savings", 0) > 0 else ""
                await _edit_rich_html(q.message, format_product_card_rich(p, db=db, selected_coupon=sel, active_alert=al), format_product_card(p, db=db, selected_coupon=sel, active_alert=al), product_keyboard(p, active_alert=al, coupon_code=_rcode))

        elif action in ("bill", "coupons"):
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
                _bc = json.loads(p.coupons_json or "[]")
                _bd, _bfm, _bp = _plat_fees(db, getattr(p, "platform", ""), getattr(p, "url", ""))
                _bb = calculate_final_bill(p.current_price, _bc, _bd, _bfm, _bp, selected_coupon=sel)
                _bcode = _bb.get("best_coupon_code", "") if _bb.get("best_coupon_savings", 0) > 0 else ""
                await _edit_rich_html(
                    q.message,
                    format_product_card_rich(p, db=db, selected_coupon=sel, active_alert=al),
                    format_product_card(p, db=db, selected_coupon=sel, active_alert=al),
                    product_keyboard(p, active_alert=al, coupon_code=_bcode),
                )

        elif action == "colors":
            pid = int(parts[1])
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                r_html, fb_html, kb = _render_color_picker_rich_bundle(p)
                await _navigate_rich(context.bot, chat_id, q.message, r_html, fb_html, kb)

        elif action == "pick_col":
            pid, cidx = int(parts[1]), int(parts[2])
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                colors = json.loads(getattr(p, "colors_json", "[]") or "[]")
                if 0 <= cidx < len(colors):
                    target_c = colors[cidx]
                    c_sku = str(target_c.get("sku") or "")
                    c_name = str(target_c.get("color") or c_sku or "Colour")
                    # If user tapped the already-open colour, return in-place without wasting a scrape!
                    if (c_sku and c_sku.lower() == (p.sku or "").lower()) or bool(target_c.get("selected")):
                        sel = SELECTED_COUPON.get((chat_id, p.id), "")
                        al = _get_user_alert(db, chat_id, p.id)
                        _bc = json.loads(p.coupons_json or "[]")
                        _bd, _bfm, _bp = _plat_fees(db, getattr(p, "platform", ""), getattr(p, "url", ""))
                        _bb = calculate_final_bill(p.current_price, _bc, _bd, _bfm, _bp, selected_coupon=sel)
                        _bcode = _bb.get("best_coupon_code", "") if _bb.get("best_coupon_savings", 0) > 0 else ""
                        await _edit_rich_html(
                            q.message,
                            format_product_card_rich(p, db=db, selected_coupon=sel, active_alert=al),
                            format_product_card(p, db=db, selected_coupon=sel, active_alert=al),
                            product_keyboard(p, active_alert=al, coupon_code=_bcode),
                        )
                    else:
                        c_url = str(target_c.get("url") or f"https://www.ajio.com/p/{c_sku}")
                        wait = await q.message.reply_text(
                            f"<b>🎨 Checking {html.escape(c_name)} live…</b>",
                            parse_mode=ParseMode.HTML,
                        )
                        try:
                            new_p = await upsert_and_scrape_product(db, c_url, chat_id=chat_id, trigger="COLOR_SWITCH")
                            await _send_product_card(context.bot, chat_id, new_p, db, delete_msg=wait, keep_prev=True)
                        except Exception as exc:
                            await _edit_card(wait, f"<b>❌ {html.escape(c_name)} scrape error: {html.escape(str(exc)[:180])}</b>")

        elif action == "track_all_col":
            pid = int(parts[1])
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                colors = json.loads(getattr(p, "colors_json", "[]") or "[]")
                if not colors:
                    await q.message.reply_text("<b>🎨 No other colours available.</b>", parse_mode=ParseMode.HTML)
                else:
                    wait = await q.message.reply_text(
                        f"<b>⚡ Scraping {len(colors)} colours live...</b>",
                        parse_mode=ParseMode.HTML,
                    )
                    sem = asyncio.Semaphore(5)
                    results_lines = []
                    btn_rows = []
                    _junk_c2 = {"image", "img", "photo", "picture", "thumbnail", "swatch", "product", "product image", "current", "default", "na", "none"}
                    _p_fresh = bool(p.last_checked_at and (datetime.now(timezone.utc) - _as_utc(p.last_checked_at)) < timedelta(minutes=3))

                    async def _scrape_col(c_idx, c_item):
                        c_nm = str(c_item.get("color") or "").strip()
                        c_sku = str(c_item.get("sku") or "").strip()
                        c_u = str(c_item.get("url") or f"https://www.ajio.com/p/{c_sku}")
                        is_cur = (c_sku.lower() == (p.sku or "").lower()) or bool(c_item.get("selected"))
                        async with sem:
                            cdb = SessionLocal()
                            try:
                                if is_cur and _p_fresh:
                                    cp = cdb.query(Product).filter(Product.id == p.id).first()
                                else:
                                    cp = await upsert_and_scrape_product(cdb, c_u, chat_id=chat_id, trigger="COLOR_SWITCH")
                                real_col = (getattr(cp, "color", "") or "").strip()
                                if real_col and real_col.lower() not in _junk_c2 and not real_col.lower().startswith("image"):
                                    disp_col = real_col[:24]
                                elif c_nm and c_nm.lower() not in _junk_c2 and not c_nm.lower().startswith("image"):
                                    disp_col = c_nm[:24]
                                else:
                                    disp_col = f"Colour {c_idx + 1}"
                                szs = json.loads(cp.sizes_json or "[]")
                                is_cp_oos = is_product_out_of_stock(szs)
                                if is_cp_oos:
                                    st = "⛔ Sold Out"
                                else:
                                    in_sz = [s["size"] for s in szs if s.get("in_stock") and str(s.get("size") or "").lower() not in ("one size", "os", "free size")][:5]
                                    st = f"🟢 ₹{cp.final_payable:,} ({', '.join(in_sz)})" if in_sz else f"🟢 ₹{cp.final_payable:,} · In Stock"
                                return (True, cp.id, disp_col, st, not is_cp_oos, c_idx)
                            except Exception as exc:
                                fallback_nm = c_nm if (c_nm and c_nm.lower() not in _junk_c2) else f"Colour {c_idx + 1}"
                                return (False, 0, fallback_nm, f"❌ {str(exc)[:45]}", None, c_idx)
                            finally:
                                cdb.close()

                    res_list = await asyncio.gather(*(_scrape_col(i, c) for i, c in enumerate(colors[:12])))
                    # Persist discovered real colour names & stock status back into p.colors_json!
                    try:
                        changed_cols = False
                        for ok, _cpid, cnm, _st, c_in_st, c_idx in res_list:
                            if ok and 0 <= c_idx < len(colors):
                                if cnm and not cnm.startswith("Colour "):
                                    colors[c_idx]["color"] = cnm
                                    changed_cols = True
                                if c_in_st is not None:
                                    colors[c_idx]["in_stock"] = c_in_st
                                    changed_cols = True
                        if changed_cols:
                            p.colors_json = json.dumps(colors)
                            db.commit()
                    except Exception:
                        try:
                            db.rollback()
                        except Exception:
                            pass
                    ok_c = 0
                    eff_plat = getattr(p, "platform", "") or detect_platform(getattr(p, "url", "")) or "ajio"
                    pm = get_platform_meta(eff_plat)
                    tbl_rows = ["<tr><th><b>Colour</b></th><th><b>Live Stock &amp; Price</b></th></tr>"]
                    for ok, cpid, cnm, st, _cst, _ci in res_list:
                        results_lines.append(f"<b>• {html.escape(cnm)}: {html.escape(st)}</b>")
                        tbl_rows.append(f"<tr><td><b>{html.escape(cnm[:20])}</b></td><td><b>{html.escape(st)}</b></td></tr>")
                        if ok:
                            ok_c += 1
                            b_st = "danger" if ("Sold Out" in st or "Out of Stock" in st) else "success"
                            btn_rows.append([styled_btn(f"🎨 {cnm[:16]} · {st[:22]}", callback_data=f"open:{cpid}", style=b_st)])
                    btn_rows.append([
                        styled_btn("📦 Watchlist", callback_data="menu:list", style="success"),
                        styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary"),
                    ])
                    kb_all = InlineKeyboardMarkup(btn_rows[:16])
                    rich_all = (
                        f"<p><b>🎨 ALL COLOURS LIVE ({ok_c}/{len(res_list)})</b></p>"
                        f"<p><b>{pm['icon']} [{pm['badge']}] {html.escape(p.brand.upper())} — {html.escape(p.title[:55])}</b></p>"
                        f"<table>{''.join(tbl_rows)}</table>"
                        f"<p><b>Tap any colour below to open its full card, sizes &amp; alert options.</b></p>"
                    )
                    fb_all = (
                        f"<b>🎨 ALL COLOURS LIVE ({ok_c}/{len(res_list)})</b>\n"
                        f"<blockquote><b>{pm['icon']} [{pm['badge']}] {html.escape(p.brand.upper())} — {html.escape(p.title[:55])}</b></blockquote>\n"
                        f"<blockquote>" + "\n".join(results_lines) + "</blockquote>"
                    )
                    try:
                        await wait.delete()
                    except Exception:
                        pass
                    await _send_rich_html(context.bot, chat_id, rich_all, fb_all, reply_markup=kb_all, clean_prev=False)

        # --- 3-STEP NEW ALERT WIZARD ---
        elif action == "al_start":
            pid = int(parts[1])
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                await _prompt_alert_price_step(q.message.reply_text, chat_id, p, bot=context.bot, msg=q.message)

        elif action == "al_p":
            pid, target = int(parts[1]), int(parts[2])
            PENDING_INPUT.pop(chat_id, None)
            PENDING_SIZE_PICK.pop((chat_id, pid, 0), None)
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                await _prompt_alert_size_step(q.message.reply_text, p, target, bot=context.bot, chat_id=chat_id, msg=q.message, preselect=[])

        elif action == "al_szt":
            pid, target, edit_aid, sz = int(parts[1]), int(parts[2]), int(parts[3]), parts[4]
            pk = (chat_id, pid, edit_aid)
            cur_sel = list(PENDING_SIZE_PICK.get(pk) or [])
            if sz in cur_sel:
                cur_sel.remove(sz)
            else:
                cur_sel.append(sz)
            PENDING_SIZE_PICK[pk] = cur_sel
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                await _prompt_alert_size_step(q.message.reply_text, p, target, edit_aid=edit_aid, bot=context.bot, chat_id=chat_id, msg=q.message)

        elif action == "al_szok":
            pid, target, edit_aid = int(parts[1]), int(parts[2]), int(parts[3])
            pk = (chat_id, pid, edit_aid)
            sel_list = list(PENDING_SIZE_PICK.pop(pk, None) or [])
            joined_sz = ",".join(sel_list)[:60] if sel_list else "ALL"
            if edit_aid > 0:
                al = db.query(Alert).filter(Alert.id == edit_aid, Alert.chat_id == chat_id).first()
                if al:
                    al.target_size = joined_sz
                    db.commit()
                    db.refresh(al)
                    rich_h, fb_h, kb = _render_single_alert_manager_bundle(al)
                    await _navigate_rich(context.bot, chat_id, q.message, "<p><b>✅ Sizes updated!</b></p>" + rich_h, "<b>✅ Sizes updated!</b>\n\n" + fb_h, kb)
            else:
                p = db.query(Product).filter(Product.id == pid).first()
                if p:
                    await _prompt_alert_time_step(q.message.reply_text, chat_id, p, target, joined_sz, bot=context.bot, msg=q.message)

        elif action == "al_sz":
            pid, target, sz = int(parts[1]), int(parts[2]), parts[3]
            PENDING_SIZE_PICK.pop((chat_id, pid, 0), None)
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                await _prompt_alert_time_step(q.message.reply_text, chat_id, p, target, sz, bot=context.bot, msg=q.message)

        elif action == "al_save":
            pid, target, sz, mins = int(parts[1]), int(parts[2]), parts[3], max(1, int(parts[4]))
            st_prev = PENDING_INPUT.pop(chat_id, None) or {}
            if sz == "__PENDING__":
                sz = str(st_prev.get("target_size") or "ALL")[:60]
            p = db.query(Product).filter(Product.id == pid).first()
            if p:
                _is_cpn_mode = (target == -1)
                al = Alert(
                    chat_id=chat_id,
                    product_id=pid,
                    alert_type="coupon" if _is_cpn_mode else "combo",
                    target_price=target,
                    target_size=sz,
                    check_interval_min=mins,
                    coupon_alert=_is_cpn_mode,
                    coupon_remove_alert=_is_cpn_mode,
                    last_seen_coupon=(p.best_coupon_code or "").strip().upper(),
                    last_seen_coupon_savings=int(p.best_coupon_savings or 0),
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
                    chat_id=chat_id,
                )
                db.refresh(al)
                await _show_alert_manager_card(context.bot, chat_id, q.message, al, prefix_html="<b>✅ Alert Saved!</b>")

        # --- PRODUCT TRACKING ANALYTICS / INSIGHTS ---
        elif action == "p_stats":
            pid = int(parts[1])
            aid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            sc_arg = parts[3] if len(parts) > 3 else "auto"
            rich_h, fb_h, kb = _render_product_analytics_bundle(db, pid, alert_id=aid, scope=sc_arg)
            await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)

        elif action == "p_stats_det":
            pid = int(parts[1])
            aid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            sc_arg = parts[3] if len(parts) > 3 else "auto"
            tab_arg = parts[4] if len(parts) > 4 else "all"
            pg_arg = int(parts[5]) if len(parts) > 5 and parts[5].isdigit() else 0
            rich_h, fb_h, kb = _render_product_detail_analytics_bundle(
                db, pid, alert_id=aid, scope=sc_arg, tab=tab_arg, page=pg_arg
            )
            await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)

        elif action == "p_stats_clr":
            pid = int(parts[1])
            aid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            sc_arg = parts[3] if len(parts) > 3 else "auto"
            _owns_al = bool(aid > 0 and db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first())
            _owns_pr = bool(db.query(UserWatch).filter(UserWatch.chat_id == chat_id, UserWatch.product_id == pid).first())
            if not (_is_admin(chat_id) or _owns_al or _owns_pr):
                await q.answer("⛔ Only your own tracked items can be reset.", show_alert=True)
                return
            rst_key = f"stats_reset:a:{aid}" if (aid > 0 and sc_arg != "all") else f"stats_reset:p:{pid}"
            set_setting(db, rst_key, str(time.time()))
            rich_h, fb_h, kb = _render_product_analytics_bundle(db, pid, alert_id=aid, scope=sc_arg)
            await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)

        # --- MANAGE EXISTING ALERTS ---
        elif action == "al_mg":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                await _show_alert_manager_card(context.bot, chat_id, q.message, al)
            else:
                await q.message.reply_text("<b>⚠️ Alert not found or already deleted.</b>", parse_mode=ParseMode.HTML)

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
                if target == -1:
                    al.alert_type = "coupon"
                    al.coupon_alert = True
                elif (al.alert_type or "").lower() == "coupon":
                    al.alert_type = "combo"
                db.commit()
                db.refresh(al)
                await _show_alert_manager_card(context.bot, chat_id, q.message, al, prefix_html="<b>✅ Price rule updated!</b>")

        elif action == "al_cmenu":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                rich_h, fb_h, kb = _render_coupon_alert_menu_bundle(al)
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)

        elif action in ("al_cnew", "al_coup"):
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                cur_on = bool(getattr(al, "coupon_alert", False) or (al.alert_type or "").lower() == "coupon" or al.target_price == -1)
                al.coupon_alert = not cur_on
                if not al.coupon_alert and (al.alert_type or "").lower() == "coupon":
                    al.alert_type = "combo"
                    if al.target_price == -1:
                        al.target_price = 0
                db.commit()
                db.refresh(al)
                rich_h, fb_h, kb = _render_coupon_alert_menu_bundle(al)
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)

        elif action == "al_crem":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.coupon_remove_alert = not bool(getattr(al, "coupon_remove_alert", False))
                if al.coupon_remove_alert and al.product:
                    al.last_seen_coupon = (al.product.best_coupon_code or "").strip().upper()
                    al.last_seen_coupon_savings = int(al.product.best_coupon_savings or 0)
                db.commit()
                db.refresh(al)
                rich_h, fb_h, kb = _render_coupon_alert_menu_bundle(al)
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)

        elif action == "al_call":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                both_on = bool(getattr(al, "coupon_alert", False)) and bool(getattr(al, "coupon_remove_alert", False))
                new_state = not both_on
                al.coupon_alert = new_state
                al.coupon_remove_alert = new_state
                if not new_state and (al.alert_type or "").lower() == "coupon":
                    al.alert_type = "combo"
                    if al.target_price == -1:
                        al.target_price = 0
                if new_state and al.product:
                    al.last_seen_coupon = (al.product.best_coupon_code or "").strip().upper()
                    al.last_seen_coupon_savings = int(al.product.best_coupon_savings or 0)
                db.commit()
                db.refresh(al)
                rich_h, fb_h, kb = _render_coupon_alert_menu_bundle(al)
                await _navigate_rich(context.bot, chat_id, q.message, rich_h, fb_h, kb)

        elif action == "al_mg_s":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al and al.product:
                existing_sz = [x.strip() for x in (al.target_size or "").split(",") if x.strip() and x.strip().upper() != "ALL"]
                await _prompt_alert_size_step(q.message.reply_text, al.product, al.target_price or 0, edit_aid=aid, bot=context.bot, chat_id=chat_id, msg=q.message, preselect=existing_sz)

        elif action == "al_es":
            aid, sz = int(parts[1]), parts[2]
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.target_size = sz
                db.commit()
                db.refresh(al)
                await _show_alert_manager_card(context.bot, chat_id, q.message, al, prefix_html="<b>✅ Size updated!</b>")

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
                await _show_alert_manager_card(context.bot, chat_id, q.message, al, prefix_html=f"<b>✅ Check time updated ({mins} min)!</b>")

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
                    chat_id=chat_id,
                )
                await _show_alert_manager_card(context.bot, chat_id, q.message, al)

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
                    chat_id=chat_id,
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
                    f"💳 Auto-check paused (0 credits used).\n"
                    f"📋 Product is safe in your Watchlist &amp; Alerts — resume anytime!</b></blockquote>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
            else:
                await q.message.reply_text("<b>⚠️ Alert not found or already deleted.</b>", parse_mode=ParseMode.HTML)

        elif action == "al_snooze":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                wake_utc = datetime.now(timezone.utc) + timedelta(hours=6)
                al.snoozed_until = wake_utc
                db.commit()
                wake_ist = wake_utc.astimezone(IST).strftime("%I:%M %p IST")
                p_title = f"{al.product.brand} — {al.product.title}"[:120] if al.product else f"Alert #{aid}"
                add_activity_log(db, event_type="ALERT_SAVE", status="INFO", site_url=al.product.url if al.product else "", product_title=p_title, details=f"🔕 Alert #{aid} snoozed 6h (until {wake_ist})", credits_used=0, chat_id=chat_id)
                kb = InlineKeyboardMarkup([
                    [styled_btn("🔔 Unsnooze Now", callback_data=f"al_unsnooze:{al.id}", style="success"),
                     styled_btn("⏸️ Pause Alert", callback_data=f"al_pause:{al.id}", style="danger")],
                    [styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")],
                ])
                await q.message.reply_text(
                    f"<b>🔕 Alert Snoozed for 6 Hours</b>\n"
                    f"<blockquote><b>📦 {html.escape(p_title[:75])}\n"
                    f"⏰ Resumes at {wake_ist}\n"
                    f"⚡ Still wakes immediately if price drops further or an OOS size restocks.</b></blockquote>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                )
            else:
                await q.message.reply_text("<b>⚠️ Alert not found or already deleted.</b>", parse_mode=ParseMode.HTML)

        elif action == "al_unsnooze":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.snoozed_until = None
                db.commit()
                await _edit_card(
                    q.message,
                    f"<b>🔔 Snooze Cleared!</b>\n<blockquote><b>Alert #{al.id} is live again.</b></blockquote>",
                    InlineKeyboardMarkup([[styled_btn("🏠 Main Menu", callback_data="menu:home", style="primary")]]),
                )

        elif action == "cb_reset":
            pid = int(parts[1])
            _owns_cb = bool(db.query(UserWatch).filter(UserWatch.chat_id == chat_id, UserWatch.product_id == pid).first())
            if not (_is_admin(chat_id) or _owns_cb):
                await q.answer("⛔ Access denied.", show_alert=True)
                return
            p_cb = db.query(Product).filter(Product.id == pid).first()
            if p_cb:
                p_cb.consecutive_errors = 0
                p_cb.last_error = ""
                p_cb.circuit_open_until = None
                p_cb.circuit_paused = False
                db.commit()
                add_activity_log(db, event_type="CIRCUIT_RESET", status="INFO", site_url=p_cb.url, product_title=f"{p_cb.brand} — {p_cb.title}"[:120], details="🔄 Dead-link circuit breaker reset manually", credits_used=0, chat_id=chat_id)
                await q.message.reply_text(
                    f"<b>🔄 Link Reactivated!</b>\n<blockquote><b>{html.escape(p_cb.brand)} — {html.escape(p_cb.title[:60])}\nScheduled checks resumed.</b></blockquote>",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[
                        styled_btn("🔄 Check Now", callback_data=f"refresh:{p_cb.id}", style="success"),
                        styled_btn("🏠 Home", callback_data="menu:home", style="primary"),
                    ]]),
                )

        elif action == "al_resume":
            aid = int(parts[1])
            al = db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).first()
            if al:
                al.is_active = True
                al.snoozed_until = None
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
                    chat_id=chat_id,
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
                    f"⏱️ Live checks resumed every {al.check_interval_min or 5} min.</b></blockquote>",
                    kb,
                )
            else:
                await q.message.reply_text("<b>⚠️ Alert not found or already deleted.</b>", parse_mode=ParseMode.HTML)

        elif action == "untrack":
            pid = int(parts[1])
            p = db.query(Product).filter(Product.id == pid).first()
            p_nm = html.escape(f"{p.brand} — {p.title[:45]}" if p else f"Product #{pid}")
            await q.message.reply_text(
                f"<b>🗑️ Remove from Watchlist?</b>\n<blockquote><b>{p_nm}\nThis will also delete any active alerts for this item.</b></blockquote>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[
                    styled_btn("✅ Yes, Remove", callback_data=f"untrack_ok:{pid}", style="danger"),
                    styled_btn("⬅️ Cancel", callback_data=f"back_p:{pid}", style="primary"),
                ]]),
            )

        elif action == "untrack_ok":
            pid = int(parts[1])
            db.query(UserWatch).filter(UserWatch.chat_id == chat_id, UserWatch.product_id == pid).delete()
            db.query(Alert).filter(Alert.chat_id == chat_id, Alert.product_id == pid).delete()
            db.commit()
            await _edit_card(
                q.message,
                "<b>🗑️ Product and its alerts removed.</b>",
                InlineKeyboardMarkup([[styled_btn("🏠 Home", callback_data="menu:home", style="primary")]]),
            )

        elif action == "del_al":
            aid = int(parts[1])
            db.query(Alert).filter(Alert.id == aid, Alert.chat_id == chat_id).delete()
            db.commit()
            await _edit_card(q.message, "<b>🗑️ Alert deleted.</b>", InlineKeyboardMarkup([[styled_btn("🔔 Alerts", callback_data="menu:alerts", style="primary"), styled_btn("🏠 Home", callback_data="menu:home", style="primary")]]))
    except Exception as exc:
        logger.exception("Callback error on %s", q.data)
        try:
            await q.message.reply_text(f"<b>⚠️ Action Error: {html.escape(str(exc)[:180])}</b>", parse_mode=ParseMode.HTML)
        except Exception:
            pass
    finally:
        db.close()


# ==================== FAST CONCURRENT PER-ALERT BACKGROUND MONITOR ====================
_IN_FLIGHT_PIDS: set = set()
_SCHED_LOCK = asyncio.Lock()


async def run_scheduled_checks(context: ContextTypes.DEFAULT_TYPE, force_all: bool = False) -> int:
    if _SCHED_LOCK.locked() and not force_all:
        return 0
    async with _SCHED_LOCK:
        return await _run_scheduled_checks_inner(context, force_all=force_all)


async def _run_scheduled_checks_inner(context: ContextTypes.DEFAULT_TYPE, force_all: bool = False) -> int:
    now = datetime.now(timezone.utc)
    db = SessionLocal()
    due_urls: List[Tuple[int, str]] = []
    cooldown_min = DEFAULT_ALERT_COOLDOWN_MIN
    coupon_min_delta = DEFAULT_COUPON_DROP_MIN_DELTA
    try:
        in_quiet = _is_in_ist_quiet_hours(db, now)
        MONITOR_STATS["quiet_mode_active"] = in_quiet
        if not force_all and in_quiet:
            return 0
        cooldown_min = _get_alert_cooldown_min(db)
        coupon_min_delta = _get_coupon_drop_min_delta(db)
        global_interval = _get_interval_minutes(db)
        adaptive_on = get_setting_str(db, "adaptive_polling", "0") == "1"
        products = db.query(Product).all()
        for prod in products:
            if prod.id in _IN_FLIGHT_PIDS:
                continue
            active_alerts = db.query(Alert).filter(Alert.product_id == prod.id, Alert.is_active == True).all()
            if not force_all:
                if not active_alerts:
                    continue
                if getattr(prod, "circuit_paused", False):
                    continue
                open_until = _as_utc(getattr(prod, "circuit_open_until", None))
                if open_until and now < open_until:
                    continue
                intervals = [a.check_interval_min for a in active_alerts if a.check_interval_min and a.check_interval_min > 0]
                due_min = min(intervals) if intervals else global_interval
                # Adaptive Smart Polling (only when explicitly enabled & no custom alert interval / Any-Drop alert)
                if adaptive_on and not intervals and prod.current_price and prod.avg_price and due_min < 30:
                    _has_near_target = any(
                        (not a.target_price or a.target_price <= 0) or prod.current_price <= int(a.target_price * 1.12)
                        for a in active_alerts
                    )
                    if not _has_near_target and prod.current_price >= prod.avg_price and not getattr(prod, "pre_sale_hike", False):
                        due_min = min(60, due_min * 2)
                last_chk = _as_utc(prod.last_checked_at)
                # 15s ticker grace so a 5-min alert fires right at 5m00s instead of drifting to 6m
                if last_chk and (now - last_chk) < timedelta(seconds=max(30, due_min * 60 - 15)):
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
        if pid in _IN_FLIGHT_PIDS:
            return
        _IN_FLIGHT_PIDS.add(pid)
        try:
          async with sem:
            ldb = SessionLocal()
            try:
                pre_prod = ldb.query(Product).filter(Product.id == pid).first()
                prev_coupon = (getattr(pre_prod, "best_coupon_code", "") or "").strip().upper() if pre_prod else ""
                prev_payable = int(getattr(pre_prod, "final_payable", 0) or 0) if pre_prod else 0
                prev_savings = int(getattr(pre_prod, "best_coupon_savings", 0) or 0) if pre_prod else 0
                prev_atl = int(getattr(pre_prod, "all_time_low", 0) or 0) if pre_prod else 0

                prod = await upsert_and_scrape_product(ldb, url, trigger=trig_name, product_id=pid)
                checked += 1
                MONITOR_STATS["total_ok"] += 1

                if (
                    int(getattr(prod, "consecutive_errors", 0) or 0) > 0
                    or getattr(prod, "circuit_paused", False)
                    or getattr(prod, "circuit_open_until", None) is not None
                ):
                    prod.consecutive_errors = 0
                    prod.last_error = ""
                    prod.circuit_open_until = None
                    prod.circuit_paused = False
                    ldb.commit()

                sizes = json.loads(prod.sizes_json or "[]")
                is_oos = is_product_out_of_stock(sizes)
                in_stock_raw = [str(s.get("size") or "").strip() for s in sizes if s.get("in_stock") and str(s.get("size") or "").strip()]
                in_stock_norm = {_normalize_size_token(x) for x in in_stock_raw if _normalize_size_token(x)}
                avail_preview = ", ".join(in_stock_raw[:6]) if in_stock_raw else "None"

                # Loot Channel Auto-Poster hook
                prod._loot_meta = {"is_true_atl": (prev_atl > 0 and prod.current_price > 0 and prod.current_price < prev_atl)}
                await _maybe_post_loot_deal(context.bot, ldb, prod)

                # Coupon Drop Diff
                new_coupon = (prod.best_coupon_code or "").strip().upper()
                new_payable = int(prod.final_payable or 0)
                new_savings = int(prod.best_coupon_savings or 0)
                payable_drop = (prev_payable - new_payable) if (prev_payable > 0 and new_payable > 0) else 0
                coupon_improved = bool(new_coupon) and new_savings > 0 and (
                    (new_coupon != prev_coupon) or (new_savings > prev_savings)
                )
                is_coupon_drop = (not is_oos) and coupon_improved and (payable_drop >= coupon_min_delta)

                _target_pids = list({pid, prod.id})
                alerts = ldb.query(Alert).filter(Alert.product_id.in_(_target_pids), Alert.is_active == True).all()

                verdicts: List[str] = []
                for al in alerts:
                    tgt_sz_raw = (al.target_size or "ALL").strip()
                    tgt_parts = [x.strip() for x in tgt_sz_raw.split(",") if x.strip()]
                    is_all_sz = (not tgt_parts) or any(x.upper() == "ALL" for x in tgt_parts)
                    matched_sz_list = [] if is_all_sz else [x for x in tgt_parts if _normalize_size_token(x) in in_stock_norm]
                    size_ok = (not is_oos) and (is_all_sz or bool(matched_sz_list))
                    matched_sz_lbl = "In Stock" if is_all_sz else f"Size {', '.join(matched_sz_list)} In Stock"
                    was_in_stock = bool(getattr(al, "last_seen_in_stock", False))
                    just_restocked = (not was_in_stock) and size_ok and (al.last_triggered_at is not None)
                    if was_in_stock != size_ok:
                        al.last_seen_in_stock = size_ok
                        ldb.commit()

                    if is_oos:
                        verdicts.append("⏭️ No Alert: Product completely Out of Stock")
                        continue

                    reason = ""
                    skip_why = ""
                    _atype = (al.alert_type or "combo").strip().lower()
                    _cpn_alert_on = bool(getattr(al, "coupon_alert", False) or _atype == "coupon" or (al.target_price == -1))
                    _cpn_rem_on = bool(getattr(al, "coupon_remove_alert", False))
                    _last_al_cpn = (getattr(al, "last_alerted_coupon", "") or "").strip().upper()
                    _prev_seen_cpn = (getattr(al, "last_seen_coupon", "") or prev_coupon or "").strip().upper()
                    _prev_seen_sav = int(getattr(al, "last_seen_coupon_savings", 0) or prev_savings or 0)
                    _has_active_cpn = bool(new_coupon) and new_savings > 0
                    _cpn_removed = _cpn_rem_on and bool(_prev_seen_cpn) and (_prev_seen_sav > 0) and (not _has_active_cpn)
                    _cpn_new_or_better = _has_active_cpn and (
                        (new_coupon != _last_al_cpn)
                        or (new_savings > _prev_seen_sav)
                        or (getattr(al, "last_alerted_payable", None) is not None and new_payable > 0 and new_payable < int(al.last_alerted_payable))
                    )
                    # Persist latest seen coupon state on alert so next check detects removal accurately
                    if _prev_seen_cpn != new_coupon or _prev_seen_sav != new_savings:
                        al.last_seen_coupon = new_coupon
                        al.last_seen_coupon_savings = new_savings
                        ldb.commit()

                    if _atype == "coupon" or al.target_price == -1:
                        if size_ok and _cpn_new_or_better:
                            reason = f"<b>🎟️ NEW COUPON ALERT! {html.escape(new_coupon)} (-₹{new_savings:,}) → Final ₹{new_payable:,}</b>"
                        else:
                            if not size_ok:
                                skip_why = f"⏭️ No Alert: Size {tgt_sz_raw} Out of Stock (In Stock: {avail_preview})"
                            elif not _has_active_cpn:
                                skip_why = "⏭️ No Alert: No active coupon yet"
                            else:
                                skip_why = f"⏭️ No Alert: Same coupon {new_coupon} (-₹{new_savings:,})"
                    elif _atype not in ("price", "restock"):
                        price_ok = (not al.target_price or al.target_price <= 0) or (prod.current_price <= al.target_price)
                        if price_ok and size_ok:
                            sz_txt = html.escape(matched_sz_lbl)
                            p_txt = f"Now ₹{prod.current_price:,}" if (not al.target_price or al.target_price <= 0) else f"₹{prod.current_price:,} (≤ ₹{al.target_price:,})"
                            reason = f"<b>🔔 ALERT MATCHED! {p_txt} · {sz_txt}</b>"
                        else:
                            why_parts = []
                            if not size_ok:
                                why_parts.append(f"Size {tgt_sz_raw} Out of Stock (In Stock: {avail_preview})")
                            if not price_ok:
                                why_parts.append(f"Price ₹{prod.current_price:,} > Target ₹{al.target_price:,}")
                            skip_why = "⏭️ No Alert: " + " & ".join(why_parts)
                    elif _atype == "price":
                        if al.target_price and prod.current_price <= al.target_price:
                            reason = f"<b>📉 PRICE DROP ALERT! Now ₹{prod.current_price:,} (Target ≤ ₹{al.target_price:,})</b>"
                        else:
                            skip_why = f"⏭️ No Alert: Price ₹{prod.current_price:,} > Target ₹{al.target_price:,}"
                    elif _atype == "restock":
                        if size_ok:
                            reason = f"<b>📏 SIZE BACK IN STOCK! {html.escape(matched_sz_lbl)} at ₹{prod.current_price:,}</b>"
                        else:
                            skip_why = f"⏭️ No Alert: Size {tgt_sz_raw} Out of Stock (In Stock: {avail_preview})"

                    coupon_drop_for_al = (
                        size_ok
                        and (
                            (_cpn_alert_on and _cpn_new_or_better)
                            or (
                                is_coupon_drop
                                and not (
                                    _last_al_cpn == new_coupon
                                    and getattr(al, "last_alerted_payable", None) is not None
                                    and new_payable >= int(al.last_alerted_payable)
                                )
                            )
                        )
                    )
                    price_dropped_further = (
                        getattr(al, "last_alerted_price", None) is not None
                        and prod.current_price > 0
                        and prod.current_price < int(al.last_alerted_price)
                    )
                    payable_dropped_further = (
                        getattr(al, "last_alerted_payable", None) is not None
                        and new_payable > 0
                        and new_payable < int(al.last_alerted_payable)
                    )
                    urgent_retrigger = price_dropped_further or payable_dropped_further or just_restocked or coupon_drop_for_al or _cpn_removed

                    if _cpn_removed and not reason:
                        reason = f"<b>❌ COUPON REMOVED! {html.escape(_prev_seen_cpn)} (-₹{_prev_seen_sav:,}) is gone · Payable now ₹{new_payable:,}</b>"
                    elif _cpn_removed and reason:
                        reason = f"<b>❌ COUPON REMOVED ({html.escape(_prev_seen_cpn)}) · </b>" + reason
                    elif not reason and coupon_drop_for_al:
                        if payable_drop > 0:
                            reason = f"<b>🎟️ NEW COUPON ALERT! {html.escape(new_coupon)} (-₹{new_savings:,}) · Payable ₹{prev_payable:,} → ₹{new_payable:,}</b>"
                        else:
                            reason = f"<b>🎟️ NEW COUPON ALERT! {html.escape(new_coupon)} (-₹{new_savings:,}) → Final ₹{new_payable:,}</b>"
                    elif reason and coupon_drop_for_al:
                        reason = f"<b>🎟️ NEW COUPON DROP! ({html.escape(new_coupon)}, -₹{payable_drop:,}) · </b>" + reason
                    elif reason and price_dropped_further:
                        diff_p = int(al.last_alerted_price) - prod.current_price
                        reason = f"<b>📉 FURTHER DROP (-₹{diff_p:,})! </b>" + reason
                    elif reason and just_restocked:
                        reason = "<b>⚡ RESTOCKED! </b>" + reason

                    if not reason:
                        if skip_why:
                            verdicts.append(skip_why)
                        continue

                    snooze_dt = _as_utc(getattr(al, "snoozed_until", None))
                    if snooze_dt and now < snooze_dt and not urgent_retrigger:
                        verdicts.append(f"🔕 Snoozed until {snooze_dt.astimezone(IST).strftime('%I:%M %p IST')}")
                        continue

                    last_trig = _as_utc(al.last_triggered_at)
                    if last_trig and (now - last_trig) < timedelta(minutes=cooldown_min) and not urgent_retrigger:
                        rem_m = max(1, int((timedelta(minutes=cooldown_min) - (now - last_trig)).total_seconds() // 60))
                        verdicts.append(f"⏳ Cooldown ({rem_m}m left, same ₹{prod.current_price:,})")
                        continue

                    try:
                        _ab, _acoup_rich, _acoup_fb, _acode = _format_alert_coupons_block(prod, ldb)
                        al_kb = alert_notification_keyboard(prod, al, coupon_code=_acode)
                        al_cap = format_alert_notification_card(prod, al, reason, db=ldb)
                        _eff_p = getattr(prod, "platform", "") or detect_platform(getattr(prod, "url", "")) or "ajio"
                        _al_img = _upgrade_ajio_image_hd(prod.image_url or "") if _eff_p == "ajio" else (prod.image_url or "")
                        _sent_photo = False
                        _sent_al_msg = None
                        if _al_img.startswith("http") and len(al_cap) <= 1020:
                            try:
                                _sent_al_msg = await context.bot.send_photo(
                                    chat_id=al.chat_id,
                                    photo=_al_img,
                                    caption=al_cap,
                                    parse_mode=ParseMode.HTML,
                                    reply_markup=al_kb,
                                )
                                _sent_photo = True
                            except Exception as _ph_exc:
                                logger.debug("Alert send_photo failed, falling back to text card: %s", _ph_exc)
                        if not _sent_photo:
                            _sent_al_msg = await context.bot.send_message(
                                chat_id=al.chat_id,
                                text=al_cap,
                                parse_mode=ParseMode.HTML,
                                reply_markup=al_kb,
                                disable_web_page_preview=False,
                            )
                        if _sent_al_msg is not None:
                            _mark_alert_notif_msg(al.chat_id, _sent_al_msg.message_id)
                        al.last_triggered_at = now
                        al.last_alerted_price = prod.current_price
                        al.last_alerted_payable = new_payable
                        al.last_alerted_coupon = new_coupon
                        al.last_seen_in_stock = True
                        al.snoozed_until = None
                        ldb.commit()
                        verdicts.append(f"🔔 Alert Sent! (Size {tgt_sz_raw} · ₹{prod.current_price:,})")
                        add_activity_log(
                            ldb,
                            event_type="ALERT_HIT",
                            status="ALERT",
                            site_url=prod.url,
                            product_title=f"{prod.brand} — {prod.title}"[:120],
                            details=f"🔔 Alert sent! Live ₹{prod.current_price:,} · Payable ₹{new_payable:,} · Size {tgt_sz_raw}",
                            credits_used=0,
                            chat_id=al.chat_id,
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
                _log_owners = {a.chat_id for a in alerts if getattr(a, "chat_id", None)}
                _single_owner = next(iter(_log_owners)) if len(_log_owners) == 1 else None
                add_activity_log(
                    ldb,
                    event_type=trig_name,
                    status=lmeta.get("status", "OOS" if is_oos else "OK"),
                    site_url=lmeta.get("visited_url", prod.url),
                    product_title=f"{prod.brand} — {prod.title}"[:120],
                    details=full_det,
                    credits_used=int(lmeta.get("credits_used") or 0),
                    chat_id=_single_owner,
                )
            except Exception as exc:
                MONITOR_STATS["total_err"] += 1
                MONITOR_STATS["last_error"] = str(exc)[:140]
                logger.warning("Failed checking product #%s: %s", pid, exc)
                try:
                    ldb.rollback()
                    if not _is_account_level_scrape_error(exc):
                        p_err = ldb.query(Product).filter(Product.id == pid).first()
                        if p_err:
                            err_n = int(getattr(p_err, "consecutive_errors", 0) or 0) + 1
                            p_err.consecutive_errors = err_n
                            p_err.last_error = str(exc)[:240]
                            if err_n in CIRCUIT_BACKOFF_HOURS:
                                hrs = CIRCUIT_BACKOFF_HOURS[err_n]
                                p_err.circuit_open_until = now + timedelta(hours=hrs)
                                ldb.commit()
                                add_activity_log(ldb, event_type="CIRCUIT_BACKOFF", status="WARN", site_url=p_err.url, product_title=f"{p_err.brand} — {p_err.title}"[:120], details=f"⏳ {err_n} errors → backing off {hrs}h", credits_used=0)
                            elif err_n >= 5 and not getattr(p_err, "circuit_paused", False):
                                p_err.circuit_paused = True
                                p_err.circuit_open_until = None
                                ldb.commit()
                                add_activity_log(ldb, event_type="CIRCUIT_OPEN", status="ERR", site_url=p_err.url, product_title=f"{p_err.brand} — {p_err.title}"[:120], details=f"🛑 Auto-paused after {err_n} errors (0 cr burned)", credits_used=0)
                                owners = {a.chat_id for a in ldb.query(Alert).filter(Alert.product_id == p_err.id, Alert.is_active == True).all()}
                                for ocid in owners:
                                    try:
                                        await context.bot.send_message(
                                            chat_id=ocid,
                                            text=(
                                                f"<b>🛑 Dead-Link Circuit Breaker Triggered</b>\n"
                                                f"<blockquote><b>📦 {html.escape((p_err.brand or '') + ' — ' + (p_err.title or '')[:60])}\n"
                                                f"Auto-paused after {err_n} consecutive failures so 0 credits are wasted.</b></blockquote>"
                                            ),
                                            parse_mode=ParseMode.HTML,
                                            reply_markup=InlineKeyboardMarkup([[
                                                styled_btn("🔄 Retry Link", callback_data=f"cb_reset:{p_err.id}", style="success"),
                                                styled_btn("🗑️ Remove", callback_data=f"untrack:{p_err.id}", style="danger"),
                                            ]]),
                                        )
                                    except Exception:
                                        pass
                            else:
                                ldb.commit()
                except Exception:
                    pass
            finally:
                ldb.close()
        finally:
            _IN_FLIGHT_PIDS.discard(pid)

    await asyncio.gather(*(_check_one(pid, url) for pid, url in due_urls))
    MONITOR_STATS["last_run_at"] = datetime.now(timezone.utc)
    MONITOR_STATS["last_checked"] = checked
    return checked



def _scrub_render_secrets(text: str) -> str:
    s = str(text or "")
    if TELEGRAM_BOT_TOKEN:
        s = s.replace(TELEGRAM_BOT_TOKEN, "[BOT_TOKEN]")
    s = re.sub(r"(api_key=)[^&\s]+", r"\1[REDACTED]", s, flags=re.I)
    s = re.sub(r"(postgres(?:ql)?://)[^\s]+", r"\1[DB_URL_REDACTED]", s, flags=re.I)
    return s


def _read_ram_mb() -> float:
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as sf:
            for line in sf:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        return round(int(parts[1]) / 1024.0, 1)
    except Exception:
        pass
    try:
        import resource
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)
    except Exception:
        return 0.0


def _collect_render_health(db, flt: str = "all", q: str = "") -> dict:
    """Live Render health diagnostics + current-deploy log extractor (secret-scrubbed)."""
    now_utc = datetime.now(timezone.utc)
    up_sec = max(0, int((now_utc - _RENDER_DEPLOY_START).total_seconds()))
    d_n, rem = divmod(up_sec, 86400)
    h_n, rem = divmod(rem, 3600)
    m_n = rem // 60
    uptime_s = f"{d_n}d {h_n}h {m_n}m" if d_n else (f"{h_n}h {m_n}m" if h_n else f"{m_n}m {rem % 60}s")

    ram_mb = _read_ram_mb()
    ram_limit = 512.0
    ram_pct = min(100, int(round((ram_mb / ram_limit) * 100))) if ram_mb > 0 else 0

    db_mode = "PostgreSQL" if os.getenv("DATABASE_URL", "").startswith(("postgres://", "postgresql://")) else "SQLite"
    db_ok, db_ms, db_err = True, 0, ""
    t0 = time.monotonic()
    try:
        db.query(Product.id).first()
        db_ms = int(round((time.monotonic() - t0) * 1000))
    except Exception as exc:
        db_ok = False
        db_err = str(exc)[:120]

    deploy_num = get_setting_str(db, "deploy_count", "1")
    commit = (os.getenv("RENDER_GIT_COMMIT") or "").strip()
    deploy_id = (os.getenv("RENDER_DEPLOY_ID") or "").strip()
    short_build = commit[:7] if commit else (deploy_id[:10] if deploy_id else "Local/Live")

    last_run_dt = MONITOR_STATS.get("last_run_at")
    mon_ok = True
    mon_ago = "Active (Idle)" if up_sec > 75 else "Starting..."
    if last_run_dt:
        if last_run_dt.tzinfo is None:
            last_run_dt = last_run_dt.replace(tzinfo=timezone.utc)
        ago_s = max(0, int((now_utc - last_run_dt).total_seconds()))
        mon_ago = f"{ago_s}s ago" if ago_s < 60 else (f"{ago_s // 60}m ago" if ago_s < 3600 else f"{ago_s // 3600}h ago")
        if ago_s > 1800:
            mon_ok = False

    with _RENDER_LOG_LOCK:
        snap = list(_RENDER_LOG_BUF)

    err_cnt = sum(1 for r in snap if r["lvl"] in ("ERROR", "CRITICAL"))
    warn_cnt = sum(1 for r in snap if r["lvl"] == "WARNING")

    problems = []
    if not db_ok:
        problems.append(f"Database unreachable: {db_err}")
    elif db_ms > 1500:
        problems.append(f"Database slow response: {db_ms} ms")
    if ram_mb >= 430:
        problems.append(f"Critical RAM usage: {ram_mb} MB / 512 MB (OOM risk)")
    elif ram_mb >= 360:
        problems.append(f"High RAM usage: {ram_mb} MB / 512 MB")
    if not mon_ok:
        problems.append(f"Monitor loop delayed (last run {mon_ago})")
    if MONITOR_STATS.get("last_error"):
        problems.append(f"Last monitor error: {_scrub_render_secrets(str(MONITOR_STATS['last_error'])[:120])}")
    if err_cnt > 0:
        problems.append(f"{err_cnt} ERROR log(s) detected in current deploy")
    if warn_cnt >= 10:
        problems.append(f"{warn_cnt} WARNING log(s) in current deploy")

    keys_now = _get_scraperapi_keys(db)
    if not keys_now:
        problems.append("No ScraperAPI keys configured")
    else:
        known_rem = [int(_KEY_LAST_REMAINING[k]) for k in keys_now if isinstance(_KEY_LAST_REMAINING.get(k), int)]
        if known_rem and sum(known_rem) <= 0:
            problems.append("All checked ScraperAPI keys have 0 credits left")

    status = "CRITICAL" if (not db_ok or ram_mb >= 430 or err_cnt >= 5) else ("WARN" if problems else "HEALTHY")

    # Filter logs by requested window / level / search keyword
    flt_u = str(flt or "all").strip().lower()
    q_low = str(q or "").strip().lower()
    now_ep = time.time()
    out_logs = []
    for r in reversed(snap):
        if flt_u == "err" and r["lvl"] not in ("ERROR", "CRITICAL", "WARNING"):
            continue
        if flt_u == "1h" and (now_ep - r["epoch"]) > 3600:
            continue
        if flt_u == "6h" and (now_ep - r["epoch"]) > 21600:
            continue
        clean_msg = _scrub_render_secrets(r["msg"])
        if q_low and q_low not in clean_msg.lower() and q_low not in r["name"].lower() and q_low not in r["lvl"].lower():
            continue
        out_logs.append({"t": r["t"], "lvl": r["lvl"], "name": r["name"], "msg": clean_msg})
        if len(out_logs) >= 180:
            break

    raw_lines = [f"[{x['t']}] [{x['lvl']}] [{x['name']}] {x['msg']}" for x in reversed(out_logs)]
    header_txt = (
        f"=== DMRX ALERT RENDER LOGS ===\n"
        f"Deploy: #{deploy_num} ({short_build}) | Uptime: {uptime_s} | Status: {status}\n"
        f"RAM: {ram_mb} MB / 512 MB ({ram_pct}%) | DB: {db_mode} ({db_ms}ms)\n"
        f"Errors: {err_cnt} | Warnings: {warn_cnt} | Filter: {flt_u}\n"
        f"==============================\n"
    )
    return {
        "status": status,
        "problems": problems,
        "deploy_num": deploy_num,
        "build": short_build,
        "started_at": _RENDER_DEPLOY_START.astimezone(IST).strftime("%d %b · %I:%M %p IST").lstrip("0"),
        "uptime": uptime_s,
        "ram_mb": ram_mb,
        "ram_pct": ram_pct,
        "db_mode": db_mode,
        "db_ok": db_ok,
        "db_ms": db_ms,
        "monitor_ago": mon_ago,
        "monitor_ok": mon_ok,
        "err_count": err_cnt,
        "warn_count": warn_cnt,
        "total_buffered": len(snap),
        "logs": out_logs,
        "raw_text": header_txt + ("\n".join(raw_lines) if raw_lines else "No matching Render logs in this deploy."),
    }

async def _notify_new_deploy(bot) -> None:
    """Sends a clean Telegram notification with persistent Deploy Counter whenever a new Render deploy goes live."""
    commit = (os.getenv("RENDER_GIT_COMMIT") or "").strip()
    deploy_id = (os.getenv("RENDER_DEPLOY_ID") or "").strip()
    build_key = deploy_id or commit or ""
    short_build = commit[:7] if commit else (deploy_id[:10] if deploy_id else "Live")
    db_mode = "PostgreSQL DB" if os.getenv("DATABASE_URL", "").startswith(("postgres://", "postgresql://")) else "SQLite DB"
    now_ist = datetime.now(IST).strftime("%I:%M %p IST · %d %b")

    prev_short = ""
    deploy_num = 1
    db = SessionLocal()
    try:
        prev_build = get_setting_str(db, "last_deployed_build", "").strip()
        if build_key and prev_build == build_key:
            return

        # Persistent deploy counter (seeds from DEPLOY_COUNT_BASE env or prior build if first time)
        raw_cnt = get_setting_str(db, "deploy_count", "").strip()
        env_base = int(os.getenv("DEPLOY_COUNT_BASE", "0") or 0)
        if raw_cnt.isdigit():
            prev_cnt = max(int(raw_cnt), env_base)
        else:
            prev_cnt = max(env_base, 1 if prev_build else 0)
        deploy_num = prev_cnt + 1
        prev_short = prev_build[:7] if prev_build else ""

        set_setting(db, "deploy_count", str(deploy_num))
        if build_key:
            set_setting(db, "last_deployed_build", build_key)
        set_setting(db, "last_deployed_at", now_ist)

        # Keep compact deploy history log in BotSetting (last 30 deploys)
        try:
            hist = json.loads(get_setting_str(db, "deploy_history_json", "[]") or "[]")
            if not isinstance(hist, list):
                hist = []
        except Exception:
            hist = []
        hist.append({"num": deploy_num, "build": short_build, "at": now_ist})
        set_setting(db, "deploy_history_json", json.dumps(hist[-30:]))

        target_chat = ADMIN_TELEGRAM_ID if ADMIN_TELEGRAM_ID > 0 else 0
        if not target_chat:
            saved_id = get_setting_str(db, "owner_chat_id", "").strip()
            if saved_id.lstrip("-").isdigit():
                target_chat = int(saved_id)
        if not target_chat:
            w = db.query(UserWatch).order_by(UserWatch.id.desc()).first()
            if w:
                target_chat = int(w.chat_id)
        if not target_chat:
            al = db.query(Alert).order_by(Alert.id.desc()).first()
            if al:
                target_chat = int(al.chat_id)

        try:
            add_activity_log(
                db,
                event_type="DEPLOY",
                status="OK",
                site_url="",
                product_title=f"Deploy #{deploy_num} ({short_build})",
                details=f"New code deployed · {db_mode}" + (f" · Prev: {prev_short}" if prev_short else ""),
                credits_used=0,
                chat_id=target_chat or 0,
            )
        except Exception:
            pass

        if not target_chat:
            return
    finally:
        db.close()

    prev_txt = f" (Prev #{deploy_num - 1} · {prev_short})" if prev_short else (f" (Prev #{deploy_num - 1})" if deploy_num > 1 else "")
    rich_h = (
        f"<p><b>🚀 NEW CODE DEPLOYED · DMRX ALERT · #{deploy_num}</b></p>"
        f"<table>"
        f"<tr><th><b>Status</b></th><th><b>Details</b></th></tr>"
        f"<tr><td><b>🟢 Bot</b></td><td><b>Live &amp; Running</b></td></tr>"
        f"<tr><td><b>🔢 Deploy Count</b></td><td><b>#{deploy_num}{html.escape(prev_txt)}</b></td></tr>"
        f"<tr><td><b>📦 Build</b></td><td><b>{html.escape(short_build)}</b></td></tr>"
        f"<tr><td><b>🗄️ Storage</b></td><td><b>{html.escape(db_mode)}</b></td></tr>"
        f"<tr><td><b>⏱️ Deployed</b></td><td><b>{html.escape(now_ist)}</b></td></tr>"
        f"</table>"
    )
    fb_h = (
        f"<b>🚀 NEW CODE DEPLOYED · DMRX ALERT · #{deploy_num}</b>\n"
        f"<blockquote>"
        f"<b>🟢 Bot: Live &amp; Running</b>\n"
        f"<b>🔢 Deploy Count: #{deploy_num}{html.escape(prev_txt)}</b>\n"
        f"<b>📦 Build: <code>{html.escape(short_build)}</code></b>\n"
        f"<b>🗄️ Storage: {html.escape(db_mode)}</b>\n"
        f"<b>⏱️ Deployed: {html.escape(now_ist)}</b>"
        f"</blockquote>"
    )
    kb = InlineKeyboardMarkup([[styled_btn("🏠 Open Home", callback_data="menu:home", style="success")]])
    try:
        await _send_rich_html(bot, target_chat, rich_h, fb_h, reply_markup=kb, clean_prev=False, track_ui=False)
        logger.info("Sent new deploy notification to chat %s (deploy=#%s, build=%s)", target_chat, deploy_num, short_build)
    except Exception as exc:
        logger.warning("Deploy notify skipped: %s", exc)



async def cmd_web(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Direct shortcut to launch DMRX ALERT Telegram Mini-App WebView."""
    msg = update.effective_message
    if not msg:
        return
    app_u = _build_app_url()
    if not app_u:
        await msg.reply_text("⚠️ WebView URL abhi configure nahi hai (HTTPS WEBAPP_BASE_URL chahiye).")
        return
    kb = InlineKeyboardMarkup([
        [styled_btn("🚀 Open DMRX ALERT WebView", web_app_url=app_u, style="success")],
        [styled_btn("🏠 Home Menu", callback_data="menu:home")],
    ])
    await msg.reply_text("👇 Niche tap karke seedha WebView kholo:", reply_markup=kb)

async def post_init(app: Application) -> None:
    """Registers clean slash commands in Telegram's / menu button and sends new-deploy alert."""
    await app.bot.set_my_commands(
        [
            BotCommand("start", "Open DMRX ALERT Dashboard"),
            BotCommand("web", "Open DMRX ALERT WebView Directly"),
            BotCommand("ai", "Chat with AI Copilot & Control Bot"),
            BotCommand("diag", "Run Full Auto-QA & AI Diagnostics"),
            BotCommand("ocrkey", "Set Free OCR.Space Key (Tag Scan)"),
            BotCommand("geminikey", "Set / Manage Gemini AI Key"),
            BotCommand("list", "My Tracked Watchlist"),
            BotCommand("alerts", "Manage Alerts (Price, Size, Time)"),
            BotCommand("status", "Live Monitor Health"),
            BotCommand("logs", "Bot Activity, Sites & Credit Logs"),
            BotCommand("checknow", "Check All Tracked Products Live"),
            BotCommand("settings", "Settings (API Keys, Cookies, Fees)"),
            BotCommand("setkey", "Add ScraperAPI Key(s) to Pool"),
            BotCommand("credits", "Check Credits of All API Keys"),
            BotCommand("proxies", "Manage & Test Proxy Pool"),
            BotCommand("setinterval", "Set Default Auto-Check Speed"),
            BotCommand("setfees", "Set Delivery & Platform Fees"),
            BotCommand("debug_last", "Inspect Last Live Fetch Debug"),
        ]
    )
    webapp_app.setup(
        token=TELEGRAM_BOT_TOKEN,
        is_admin=_is_admin,
        scrape=upsert_and_scrape_product,
        ist_today=_ist_today_str,
        hist_url=_build_history_url,
        wrap_url=_wrap_affiliate_url,
        loop=asyncio.get_running_loop(),
        get_keys=_get_scraperapi_keys,
        add_keys=_add_scraperapi_keys,
        remove_key=_remove_scraperapi_key,
        save_keys=_save_scraperapi_keys,
        check_keys=check_all_scraperapi_credits,
        get_proxies=_get_proxies,
        add_proxies=_add_proxies,
        clear_proxies=_clear_proxies,
        mask_key=mask_api_key,
        key_rem=_KEY_LAST_REMAINING,
        key_exp=_KEY_EXPIRY,
        collect_analytics=_collect_product_analytics_data,
        ajio_search=search_ajio_products,
        plat_fees=_plat_fees,
        calc_bill=calculate_final_bill,
        history_json=get_history_data_json,
        render_health=_collect_render_health,
        live_preview=_preview_product_live,
    )
    logger.info("Registered Telegram bot slash commands & Mini App bridge.")
    await _notify_new_deploy(app.bot)



_PREVIEW_CACHE: Dict[str, Tuple[float, dict]] = {}


async def _preview_product_live(url: str, chat_id: Optional[int] = None) -> dict:
    """Fast Live Preview for Mini-App Search WITHOUT saving to DB (5m RAM cache + skip slow guest-cart hang)."""
    _ck = (url or "").strip().split("?", 1)[0]
    _now = time.time()
    _hit = _PREVIEW_CACHE.get(_ck)
    if _hit and (_now - _hit[0]) < 15:
        _out_pv = dict(_hit[1])

    db = SessionLocal()
    try:
        sapi_keys = _get_scraperapi_keys(db)
        px_list = _get_proxies(db)
        d_cfg, free_min, p_cfg = _plat_fees(db, "", url)
    finally:
        db.close()

    scraped = await fetch_any_product(
        url,
        scraperapi_keys=sapi_keys,
        proxies=px_list,
        verify_coupons=False,
        force_refresh=False,
    )
    if not scraped or int(scraped.get("current_price") or 0) <= 0:
        raise ValueError("Live product details fetch nahi ho paya.")

    price = int(scraped.get("current_price") or 0)
    mrp = int(scraped.get("mrp") or 0)
    off = int(round((mrp - price) * 100 / mrp)) if (mrp > price > 0) else 0
    raw_cpns = list(scraped.get("coupons") or [])
    eff_deliv = int(scraped["scraped_delivery_fee"]) if scraped.get("scraped_delivery_fee") is not None else d_cfg
    eff_plat = int(scraped["scraped_platform_fee"]) if scraped.get("scraped_platform_fee") is not None else p_cfg
    bill = calculate_final_bill(
        selling_price=price,
        coupons=raw_cpns,
        delivery_fee_cfg=eff_deliv,
        free_delivery_min=free_min,
        platform_fee_cfg=eff_plat,
    )
    eval_cpns = bill.get("evaluated_coupons") or raw_cpns
    raw_sizes = list(scraped.get("sizes") or [])
    live_sz, oos_sz = [], []
    for s in raw_sizes:
        if isinstance(s, dict):
            nm = str(s.get("size") or s.get("name") or "").strip()
            if not nm:
                continue
            if s.get("in_stock", True):
                live_sz.append(nm)
            else:
                oos_sz.append(nm)
        else:
            nm = str(s).strip()
            if nm:
                live_sz.append(nm)
    raw_colors = list(scraped.get("colors") or [])
    colors = [
        {"name": str(c.get("name") or c.get("color") or "Variant")[:24], "url": str(c.get("url") or "")}
        for c in raw_colors[:10] if isinstance(c, dict) and c.get("url")
    ]
    _out_pv = {
        "title": str(scraped.get("title") or "Product")[:120],
        "brand": str(scraped.get("brand") or "")[:40],
        "color": str(scraped.get("color") or "")[:30],
        "platform": str(scraped.get("platform") or "ajio"),
        "price": price,
        "mrp": mrp,
        "off": off,
        "pay": int(bill.get("final_payable") or price),
        "best_coupon": str(bill.get("best_coupon_code") or ""),
        "coupon_sav": int(bill.get("best_coupon_savings") or 0),
        "deliv": int(bill.get("delivery_fee") or 0),
        "pfee": int(bill.get("platform_fee") or 0),
        "live_sizes": live_sz,
        "oos_sizes": oos_sz,
        "coupons_raw": eval_cpns[:15],
        "colors": colors,
        "img": str(scraped.get("image_url") or ""),
        "images": list(scraped.get("images") or ([scraped.get("image_url")] if scraped.get("image_url") else []))[:12],
        "url": str(scraped.get("resolved_url") or scraped.get("url") or url),
        "buy": _wrap_affiliate_url(str(scraped.get("resolved_url") or scraped.get("url") or url), str(scraped.get("platform") or "ajio")),
    }
    if len(_PREVIEW_CACHE) > 120:
        _PREVIEW_CACHE.clear()
    _PREVIEW_CACHE[_ck] = (time.time(), dict(_out_pv))
    return _out_pv


def _format_render_health_bot(db, flt: str = "all") -> Tuple[str, InlineKeyboardMarkup]:
    d = _collect_render_health(db, flt=flt, q="")
    st_icon = "🟢" if d["status"] == "HEALTHY" else ("🟡" if d["status"] == "WARNING" else "🔴")
    probs = d.get("problems") or []
    prob_lines = "\n".join(f"┃ ⚠️ {html.escape(p)}" for p in probs) if probs else "┃ ✅ Koi server problem detect nahi hui"
    logs = (d.get("logs") or [])[:8]
    log_lines = "\n".join(
        f"┃ <code>{html.escape(str(r.get('t') or ''))}</code> [{html.escape(str(r.get('lvl') or 'INFO'))}] {html.escape(str(r.get('msg') or '')[:85])}"
        for r in logs
    ) if logs else "┃ Koi matching log line nahi hai."
    title_tag = "ERRORS & WARNS" if flt == "errors" else "LIVE HEALTH"
    txt = (
        f"<b>🖥️ 𝗥𝗘𝗡𝗗𝗘𝗥 𝗛𝗘𝗔𝗟𝗧𝗛 ✦ {title_tag}</b>\n"
        f"<b>Deploy #{html.escape(str(d['deploy_num']))} ({html.escape(str(d['build']))})</b>\n\n"
        f"<b>┏━ 🩺 𝗦𝗘𝗥𝗩𝗘𝗥 𝗦𝗧𝗔𝗧𝗨𝗦</b>\n"
        f"<b>┃ {st_icon} Status  ▸ {html.escape(d['status'])}</b>\n"
        f"<b>┃ 🧠 RAM     ▸ {d['ram_mb']} MB / 512 MB ({d['ram_pct']}%)</b>\n"
        f"<b>┃ 🗄️ DB Ping ▸ {html.escape(d['db_mode'])} · {'OK ' + str(d['db_ms']) + 'ms' if d['db_ok'] else 'ERROR'}</b>\n"
        f"<b>┃ ⏱️ Uptime  ▸ {html.escape(d['uptime'])}</b>\n"
        f"<b>┃ 🤖 Monitor ▸ {html.escape(d['monitor_ago'])}</b>\n"
        f"<b>┃ 🚨 Issues  ▸ {d['err_count']} Err · {d['warn_count']} Warn</b>\n"
        f"<b>┗━━━━━━━━━━━━━━</b>\n\n"
        f"<b>┏━ 🔍 𝗣𝗥𝗢𝗕𝗟𝗘𝗠𝗦</b>\n"
        f"<b>{prob_lines}</b>\n"
        f"<b>┗━━━━━━━━━━━━━━</b>\n\n"
        f"<b>┏━ 📜 𝗥𝗘𝗖𝗘𝗡𝗧 𝗟𝗢𝗚𝗦 ({len(d.get('logs') or [])}/{d.get('total_buffered', 0)})</b>\n"
        f"<b>{log_lines}</b>\n"
        f"<b>┗━━━━━━━━━━━━━━</b>"
    )
    kb = InlineKeyboardMarkup([
        [styled_btn("🔄 Refresh", callback_data="cfg:render_health", style="success"),
         styled_btn("⚠️ Errors Only", callback_data="cfg:render_err", style="danger" if d["err_count"] else "primary")],
        [styled_btn("📄 Download Logs (.txt)", callback_data="cfg:render_txt", style="primary")],
        [styled_btn("⬅️ Admin", callback_data="adm:dash", style="primary")],
    ])
    return txt, kb


async def cmd_render(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update.effective_chat.id):
        await update.message.reply_text("<b>⛔ Admin only.</b>", parse_mode=ParseMode.HTML)
        return
    db = SessionLocal()
    try:
        txt, kb = _format_render_health_bot(db, flt="all")
    finally:
        db.close()
    await update.message.reply_text(txt, parse_mode=ParseMode.HTML, reply_markup=kb)

def _record_gemini_usage(tokens: int = 0, model: str = "", err: str = "") -> None:
    _udb = SessionLocal()
    try:
        day = _ist_today_str()
        ckey = f"gemini_calls:{day}"
        tkey = f"gemini_tokens:{day}"
        c_now = get_setting_int(_udb, ckey, 0) + 1
        t_now = get_setting_int(_udb, tkey, 0) + max(0, int(tokens or 0))
        set_setting(_udb, ckey, str(c_now))
        set_setting(_udb, tkey, str(t_now))
        if model:
            set_setting(_udb, "gemini_last_model", str(model)[:48])
        set_setting(_udb, "gemini_last_err", str(err or "")[:140])
    except Exception:
        pass
    finally:
        _udb.close()


def _get_gemini_stats(db) -> dict:
    key = _get_gemini_api_key(db)
    day = _ist_today_str()
    calls = get_setting_int(db, f"gemini_calls:{day}", 0)
    tokens = get_setting_int(db, f"gemini_tokens:{day}", 0)
    last_m = get_setting_str(db, "gemini_last_model", "") or "gemini-3.5-flash-lite"
    last_e = get_setting_str(db, "gemini_last_err", "")
    masked = (key[:4] + "•••" + key[-4:]) if len(key) >= 10 else ("Set" if key else "Not set")
    return {
        "configured": bool(key),
        "masked": masked,
        "calls_today": calls,
        "tokens_today": tokens,
        "last_model": last_m,
        "last_err": last_e,
    }


def _render_ai_menu_bundle(db) -> Tuple[str, str, InlineKeyboardMarkup]:
    st = _get_gemini_stats(db)
    qa_cnt = {"js": 0, "api": 0, "slow": 0}
    try:
        evs = webapp_app.get_diag_snapshot(80)
        qa_cnt["js"] = sum(1 for e in evs if str(e.get("kind", "")).startswith("JS_"))
        qa_cnt["api"] = sum(1 for e in evs if e.get("kind") == "API_ERR")
        qa_cnt["slow"] = sum(1 for e in evs if e.get("kind") == "SLOW_API")
    except Exception:
        pass
    st_lbl = f"🟢 Active ({st['masked']})" if st["configured"] else "🔴 Not Set"
    rich_h = (
        "<p><b>🤖 AI &amp; AUTO-QA CONTROL CENTER</b></p>"
        "<table>"
        "<tr><th><b>Item</b></th><th><b>Status</b></th></tr>"
        f"<tr><td>Gemini API Key</td><td><b>{html.escape(st_lbl)}</b></td></tr>"
        f"<tr><td>AI Usage Today</td><td><b>{st['calls_today']} calls · {st['tokens_today']:,} tokens</b></td></tr>"
        f"<tr><td>Model</td><td><b>{html.escape(st['last_model'])}</b></td></tr>"
        f"<tr><td>Captured Bugs</td><td><b>JS: {qa_cnt['js']} · API: {qa_cnt['api']} · Slow: {qa_cnt['slow']}</b></td></tr>"
        f"<tr><td>Last AI Error</td><td><b>{html.escape(st['last_err'] or 'None ✅')}</b></td></tr>"
        "</table>"
    )
    fb_h = (
        "<b>🤖 AI &amp; AUTO-QA CONTROL CENTER</b>\n"
        f"<blockquote><b>"
        f"Key: {html.escape(st_lbl)}\n"
        f"Usage Today: {st['calls_today']} calls · {st['tokens_today']:,} tokens\n"
        f"Model: {html.escape(st['last_model'])}\n"
        f"Captured Bugs: JS {qa_cnt['js']} · API {qa_cnt['api']} · Slow {qa_cnt['slow']}\n"
        f"Last AI Error: {html.escape(st['last_err'] or 'None ✅')}"
        f"</b></blockquote>"
    )
    kb = InlineKeyboardMarkup([
        [styled_btn("💬 Chat with AI Copilot", callback_data="cfg:ai_chat", style="success")],
        [styled_btn("🧪 Run Full Auto-QA + AI Report", callback_data="cfg:ai_diag", style="primary")],
        [styled_btn("🔑 Set / Change AI Key", callback_data="cfg:ai_setkey", style="primary"),
         styled_btn("🔄 Refresh", callback_data="cfg:ai_menu", style="primary")],
        [styled_btn("🗑️ Clear AI Key", callback_data="cfg:ai_clearkey", style="danger"),
         styled_btn("⬅️ Settings", callback_data="menu:settings", style="primary")],
    ])
    return rich_h, fb_h, kb


def _get_gemini_api_key(db=None) -> str:
    val = ""
    if db is not None:
        try:
            val = str(get_setting_str(db, "gemini_api_key", "") or "").strip()
        except Exception:
            val = ""
    return val or str(os.getenv("GEMINI_API_KEY", "") or "").strip()


async def cmd_ocrkey(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    msg = update.effective_message
    if not msg or not _is_admin(chat_id):
        if msg:
            await msg.reply_text("<b>🔒 Admin only command.</b>", parse_mode=ParseMode.HTML)
        return
    args = list(getattr(context, "args", None) or [])
    if args:
        ok_key = args[0].strip()
        if ok_key.lower() in ("clear", "remove", "delete", "off"):
            _odb = SessionLocal()
            try:
                set_setting(_odb, "ocrspace_api_key", "")
            finally:
                _odb.close()
            await msg.reply_text("<b>🗑️ OCR.Space key cleared (default free demo key active).</b>", parse_mode=ParseMode.HTML)
            return
        if len(ok_key) < 6:
            await msg.reply_text("<b>❌ Invalid key.</b> Usage: <code>/ocrkey YOUR_KEY</code>", parse_mode=ParseMode.HTML)
            return
        _odb = SessionLocal()
        try:
            set_setting(_odb, "ocrspace_api_key", ok_key)
        finally:
            _odb.close()
        try:
            await msg.delete()
        except Exception:
            pass
        await msg.reply_text("<b>✅ OCR.Space Key Saved!</b>\n<blockquote><b>Ab tag photo bhejo — 100% non-AI fast OCR se number scan hoga.</b></blockquote>", parse_mode=ParseMode.HTML)
        return
    PENDING_INPUT[chat_id] = {"mode": "ocr_key"}
    _odb = SessionLocal()
    try:
        cur = str(get_setting_str(_odb, "ocrspace_api_key", "") or "").strip()
    finally:
        _odb.close()
    st_t = "Custom Key Active ✅" if cur else "Using free demo key (helloworld)"
    await msg.reply_text(
        f"<b>📷 OCR.SPACE API KEY ({st_t})</b>\n"
        "<blockquote><b>Next message me apni OCR.Space key paste kar do (auto-delete ho jayegi).\nRemove karne ke liye bhejo: <code>clear</code></b></blockquote>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_geminikey(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not _is_admin(chat_id):
        await update.message.reply_text("<b>🔒 Admin only command.</b>", parse_mode=ParseMode.HTML)
        return
    args = list(getattr(context, "args", None) or [])
    if args:
        gk = args[0].strip()
        if gk.lower() in ("clear", "remove", "delete", "off"):
            _gdb = SessionLocal()
            try:
                set_setting(_gdb, "gemini_api_key", "")
            finally:
                _gdb.close()
            await update.message.reply_text("<b>🗑️ Gemini API key cleared.</b>", parse_mode=ParseMode.HTML)
            return
        if not (len(gk) >= 20 and re.match(r"^(?:AQ\.|AIza)[A-Za-z0-9._-]+$", gk)):
            await update.message.reply_text("<b>❌ Invalid key.</b> Usage: <code>/geminikey AQ....</code> (or <code>AIza...</code>)", parse_mode=ParseMode.HTML)
            return
        _gdb = SessionLocal()
        try:
            set_setting(_gdb, "gemini_api_key", gk)
        finally:
            _gdb.close()
        try:
            await update.message.delete()
        except Exception:
            pass
        await update.message.reply_text(
            "<b>✅ Gemini API Key Saved!</b>\n<blockquote><b>Ab Ajio/Reliance tag ki photo bhejo — bot auto ART number nikal kar product track karega.</b></blockquote>",
            parse_mode=ParseMode.HTML,
        )
        return

    _gdb = SessionLocal()
    try:
        cur_k = _get_gemini_api_key(_gdb)
    finally:
        _gdb.close()
    PENDING_INPUT[chat_id] = {"mode": "gemini_key"}
    st_txt = "Configured ✅" if cur_k else "Not set ❌"
    await update.message.reply_text(
        f"<b>🤖 GEMINI VISION API KEY ({st_txt})</b>\n"
        "<blockquote><b>Paste your Google AI Studio key (<code>AQ....</code> or <code>AIza...</code>) as the next message.\n"
        "Security: message auto-delete ho jayega aur key logs me print nahi hogi.\n"
        "Remove karne ke liye bhejo: <code>clear</code></b></blockquote>",
        parse_mode=ParseMode.HTML,
    )


_BOT_BOOT_UTC = datetime.now(timezone.utc)

_GEMINI_DEFAULT_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-4-hydrogen",
)


async def _discover_gemini_models_async(cli: httpx.AsyncClient, api_key: str) -> list:
    try:
        r = await cli.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            headers={"x-goog-api-key": api_key},
            timeout=10.0,
        )
        if r.status_code != 200:
            return []
        raw = (r.json() or {}).get("models") or []
        cands = []
        skip_kw = ("embedding", "imagen", "veo", "tts", "aqa", "robotics", "gemma", "learnlm", "audio")
        for m in raw:
            methods = m.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            name = str(m.get("name") or "").replace("models/", "").strip()
            nl = name.lower()
            if not nl.startswith("gemini-") or any(k in nl for k in skip_kw):
                continue
            prio = 0 if "flash-lite" in nl else (1 if "flash" in nl else (2 if "hydrogen" in nl else 3))
            cands.append((prio, name))
        cands.sort(key=lambda x: (x[0], x[1]))
        return [n for _, n in cands[:3]]
    except Exception:
        return []


def _extract_gemini_text(data: dict) -> str:
    """Safely extract all non-thought text parts from Gemini 3.x/4 responses."""
    try:
        cands = data.get("candidates") or []
        if not cands:
            return ""
        parts = (cands[0].get("content") or {}).get("parts") or []
        chunks = [str(p.get("text") or "") for p in parts if not p.get("thought") and p.get("text")]
        if not chunks:
            chunks = [str(p.get("text") or "") for p in parts if p.get("text")]
        return "".join(chunks).strip()
    except Exception:
        return ""


def _fmt_pbar(pct: int, stage: str) -> str:
    pct = max(0, min(100, int(pct)))
    filled = round(pct / 10)
    bar = "█" * filled + "░" * (10 - filled)
    return f"<code>[{bar}] {pct}%</code>\n<b>{stage}</b>"


_GEMINI_VISION_SEM = asyncio.Semaphore(4)


def _prep_tag_image_fast(image_bytes: bytes, mime_type: str = "image/jpeg"):
    """Lightly compresses/resizes tag image to max 800px JPEG for faster Gemini Vision OCR without blurring ART digits."""
    try:
        import io as _io
        from PIL import Image as _PILImage, ImageOps as _PILOps
        im = _PILImage.open(_io.BytesIO(image_bytes))
        im = _PILOps.exif_transpose(im).convert("RGB")
        w, h = im.size
        max_side = 800
        if max(w, h) > max_side:
            im.thumbnail((max_side, max_side))
        buf = _io.BytesIO()
        im.save(buf, format="JPEG", quality=82, optimize=True)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        return image_bytes, (mime_type or "image/jpeg")


async def _extract_tag_art_with_gemini(image_bytes: bytes, api_key: str, mime_type: str = "image/jpeg") -> dict:
    import base64
    opt_bytes, opt_mime = _prep_tag_image_fast(image_bytes, mime_type)
    b64 = base64.b64encode(opt_bytes).decode("ascii")
    prompt = (
        "Look ONLY next to the label 'ART:' (above the barcode on the right side of this tag). "
        "Do NOT read the address, barcode, MRP, size, or other text. "
        "Reply ONLY with the 9-to-12 digits printed right after 'ART:' (example: 443118128009)."
    )
    base_gen = {
        "temperature": 0.0,
        "maxOutputTokens": 40,
    }
    def _make_payload(with_no_think: bool) -> dict:
        gc = dict(base_gen)
        if with_no_think:
            gc["thinkingConfig"] = {"thinkingBudget": 0}
        return {
            "contents": [{
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": opt_mime, "data": b64}},
                ]
            }],
            "generationConfig": gc,
        }

    tried = set()
    queue = list(_GEMINI_DEFAULT_MODELS[:2])
    discovered = False
    last_err = ""
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=6.0)) as cli:
        while queue:
            mdl = queue.pop(0)
            if mdl in tried:
                continue
            tried.add(mdl)
            for use_nt in (True, False):
                try:
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent"
                    r = await cli.post(url, json=_make_payload(use_nt), headers={"x-goog-api-key": api_key})
                    if r.status_code == 400 and use_nt and "thinking" in (r.text or "").lower():
                        continue
                    if r.status_code != 200:
                        last_err = f"HTTP {r.status_code}: {(r.text or '')[:80]}"
                        _record_gemini_usage(0, mdl, last_err)
                        if r.status_code == 404 and not queue and not discovered:
                            discovered = True
                            for dm in await _discover_gemini_models_async(cli, api_key):
                                if dm not in tried:
                                    queue.append(dm)
                        break
                    data = r.json()
                    _tok = int((data.get("usageMetadata") or {}).get("totalTokenCount") or 0)
                    _record_gemini_usage(_tok, mdl, "")
                    txt = _extract_gemini_text(data)
                    m = re.search(r"\b([4-7]\d{8,11})\b", txt)
                    if m:
                        return {"art_no": m.group(1)}
                    raw_d = re.sub(r"\D", "", txt)
                    if re.match(r"^[4-7]\d{8,11}$", raw_d):
                        return {"art_no": raw_d}
                    return {"art_no": "", "error": "Tag par ART number clear nahi dikha."}
                except Exception as exc:
                    last_err = (str(exc) or type(exc).__name__)[:80]
                    break
    return {"art_no": "", "error": last_err or "Timeout — dobara bhejo"}


async def _extract_tag_art_with_ocrspace(image_bytes: bytes, api_key: str = "helloworld", mime_type: str = "image/jpeg") -> dict:
    """100% AI-free fast tag scanner using OCR.Space Engine 2 + strict ART regex."""
    opt_bytes, opt_mime = _prep_tag_image_fast(image_bytes, mime_type)
    eff_key = (api_key or "").strip() or "helloworld"
    t0 = time.monotonic()
    last_err = ""
    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=6.0)) as cli:
        for eng in ("2", "1"):
            try:
                files = {"file": ("tag.jpg", opt_bytes, opt_mime)}
                data = {
                    "apikey": eff_key,
                    "language": "eng",
                    "OCREngine": eng,
                    "isOverlayRequired": "false",
                    "detectOrientation": "true",
                    "scale": "true",
                }
                r = await cli.post("https://api.ocr.space/parse/image", data=data, files=files)
                if r.status_code != 200:
                    last_err = f"OCR HTTP {r.status_code}"
                    continue
                j = r.json()
                if j.get("IsErroredOnProcessing"):
                    err_m = j.get("ErrorMessage") or ["OCR error"]
                    last_err = str(err_m[0] if isinstance(err_m, list) else err_m)[:90]
                    continue
                parsed_res = j.get("ParsedResults") or []
                full_txt = "\n".join(str(p.get("ParsedText") or "") for p in parsed_res).strip()
                # Normalize common OCR typos next to ART (O->0, I/l->1)
                m_art = re.search(r"\bART\s*[:#.;-]?\s*([4-7][\dOIl ]{8,14})", full_txt, flags=re.I)
                if m_art:
                    cand = m_art.group(1).upper().replace("O", "0").replace("I", "1").replace("L", "1")
                    cand = re.sub(r"\D", "", cand)
                    if re.match(r"^[4-7]\d{8,11}$", cand):
                        return {"art_no": cand[:12], "ms": int((time.monotonic() - t0) * 1000)}
                # Fallback: standalone 12-digit or 9-digit Ajio/Reliance code (4-7 prefix)
                m_any = re.search(r"\b([4-7]\d{11}|[4-7]\d{8})\b", full_txt)
                if m_any:
                    return {"art_no": m_any.group(1), "ms": int((time.monotonic() - t0) * 1000)}
                last_err = "Tag par number clear nahi dikha."
            except Exception as exc:
                last_err = (str(exc) or type(exc).__name__)[:80]
    return {"art_no": "", "error": last_err or "OCR failed", "ms": int((time.monotonic() - t0) * 1000)}


async def handle_tag_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    msg = update.effective_message
    if not msg:
        return
    ok = await _ensure_access(chat_id, update.effective_user, context, reply_fn=msg.reply_text)
    if not ok:
        return
    has_photo = bool(msg.photo)
    has_doc_img = bool(msg.document and ((msg.document.mime_type or "").lower().startswith("image/") or (msg.document.file_name or "").lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".heic"))))
    if not has_photo and not has_doc_img:
        return

    logger.info("[PHOTO] Received tag image from chat=%s (photo=%s, doc=%s)", chat_id, has_photo, has_doc_img)
    _odb = SessionLocal()
    try:
        ocr_key = str(get_setting_str(_odb, "ocrspace_api_key", "") or os.getenv("OCRSPACE_API_KEY", "") or "helloworld").strip()
    finally:
        _odb.close()

    t_start = time.monotonic()
    st_msg = await msg.reply_text(
        _fmt_pbar(15, "📥 Photo download ho rahi hai…"),
        parse_mode=ParseMode.HTML,
    )

    async def _step(pct: int, stage: str):
        try:
            await st_msg.edit_text(_fmt_pbar(pct, stage), parse_mode=ParseMode.HTML)
        except Exception:
            pass

    try:
        if has_photo:
            _ph = msg.photo[-2] if len(msg.photo) >= 2 else msg.photo[-1]
            tg_file = await _ph.get_file()
            mime_t = "image/jpeg"
        else:
            tg_file = await msg.document.get_file()
            mime_t = (msg.document.mime_type or "image/jpeg").lower()
            if not mime_t.startswith("image/"):
                mime_t = "image/jpeg"
        img_bytes = bytes(await tg_file.download_as_bytearray())
        await _step(45, "⚡ Fast OCR se number scan ho raha hai…")
        async with _GEMINI_VISION_SEM:
            res = await _extract_tag_art_with_ocrspace(img_bytes, api_key=ocr_key, mime_type=mime_t)
    except Exception as exc:
        logger.warning("Photo OCR scan failed: %s", exc)
        await _step(100, "❌ Photo read failed — clear close-up photo bhejo.")
        return

    art_no = str(res.get("art_no") or "").strip()
    if not art_no:
        err_note = html.escape(str(res.get("error") or "Number nahi mila."))
        try:
            await st_msg.edit_text(
                f"{_fmt_pbar(100, '⚠️ ' + err_note)}\n<blockquote><b>Clear close-up photo bhejo ya direct number type karo.</b></blockquote>",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
        return

    scan_s = round(time.monotonic() - t_start, 1)
    await _step(100, f"⚡ <code>{art_no}</code> scanned ({scan_s}s) — tracking…")
    try:
        await handle_text(update, context, _override_text=art_no)
    except Exception as exc:
        logger.warning("Photo->num track failed: %s", exc)
        await _step(100, f"⚠️ <code>{art_no}</code> mila, par track fail hua — direct number bhejo.")


async def _run_ai_diag_summary(report_json: str, api_key: str) -> str:
    prompt = (
        "You are a senior SRE diagnosing a Python Telegram bot + Mini-App (DMRX ALERT) on Render Free Tier (512MB RAM). "
        "Analyze ONLY the telemetry JSON below. Reply in concise Hinglish (under 180 words) with exact bullet points:\n"
        "1. Overall Status\n2. Bugs / JS / Button Errors (exact cause + IST time)\n"
        "3. Slowest Bottlenecks (exact ms)\n4. Top 2 Concrete Fixes\n"
        "Never invent numbers or errors not present in JSON. Complete every sentence cleanly.\n\n"
        + report_json[:4800]
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 900},
    }
    tried = set()
    queue = list(_GEMINI_DEFAULT_MODELS)
    discovered = False
    async with httpx.AsyncClient(timeout=25.0) as cli:
        while queue:
            mdl = queue.pop(0)
            if mdl in tried:
                continue
            tried.add(mdl)
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent"
                r = await cli.post(url, json=payload, headers={"x-goog-api-key": api_key})
                if r.status_code != 200:
                    _record_gemini_usage(0, mdl, f"HTTP {r.status_code}")
                    if r.status_code == 404 and not queue and not discovered:
                        discovered = True
                        for dm in await _discover_gemini_models_async(cli, api_key):
                            if dm not in tried:
                                queue.append(dm)
                    continue
                data = r.json()
                _tok = int((data.get("usageMetadata") or {}).get("totalTokenCount") or 0)
                _record_gemini_usage(_tok, mdl, "")
                txt = _extract_gemini_text(data)
                if txt:
                    return txt
            except Exception:
                continue
    return ""


async def _handle_ai_chat_query(update: Update, context: ContextTypes.DEFAULT_TYPE, user_query: str):
    chat_id = update.effective_chat.id
    msg = update.effective_message
    if not msg or not _is_admin(chat_id):
        return
    _gdb = SessionLocal()
    try:
        g_key = _get_gemini_api_key(_gdb)
        if not g_key:
            await msg.reply_text("<b>❌ Gemini API key set nahi hai.</b> Pehle <code>/geminikey</code> se key add karo.", parse_mode=ParseMode.HTML)
            return
        # Build live bot state snapshot (no secrets!)
        alerts_q = _gdb.query(Alert).filter(Alert.is_active == True).order_by(Alert.id.desc()).limit(12).all()
        alerts_brief = []
        for a in alerts_q:
            pr = a.product
            alerts_brief.append({
                "id": a.id,
                "platform": getattr(pr, "platform", "ajio") if pr else "ajio",
                "title": str(getattr(pr, "title", "") or "")[:55] if pr else f"Product #{a.product_id}",
                "price": int(getattr(pr, "final_payable", 0) or getattr(pr, "current_price", 0) or 0) if pr else 0,
                "target": int(getattr(a, "target_price", 0) or 0),
            })
        total_active = _gdb.query(Alert).filter(Alert.is_active == True).count()
        total_products = _gdb.query(Product).count()
        s_keys_cnt = len(_get_scraperapi_keys(_gdb))
        interval_min = get_setting_int(_gdb, "check_interval_min", 15)
        err_rows = (
            _gdb.query(ActivityLog)
            .filter(ActivityLog.created_at >= _BOT_BOOT_UTC, ActivityLog.status.in_(["ERROR", "ERR", "FAIL", "FAILED", "WARN", "WARNING"]))
            .order_by(ActivityLog.id.desc())
            .limit(10)
            .all()
        )
        errs_6h = []
        for er in err_rows:
            _ts = getattr(er, "created_at", None)
            _ts_s = _ts.astimezone(IST).strftime("%d %b %I:%M %p") if _ts else ""
            errs_6h.append({
                "ts": _ts_s,
                "type": str(getattr(er, "event_type", "")),
                "detail": re.sub(r"key\s+[^|\s]+", "key [hidden]", str(getattr(er, "details", "") or ""), flags=re.I)[:120],
            })
        g_stats = _get_gemini_stats(_gdb)
    finally:
        _gdb.close()

    qa_events = []
    try:
        qa_events = webapp_app.get_diag_snapshot(25)
    except Exception:
        pass

    ctx_obj = {
        "active_alerts_count": total_active,
        "tracked_products_count": total_products,
        "sample_alerts": alerts_brief,
        "scraperapi_keys_count": s_keys_cnt,
        "check_interval_min": interval_min,
        "gemini_today": {"calls": g_stats["calls_today"], "tokens": g_stats["tokens_today"], "model": g_stats["last_model"]},
        "errors_last_6h": errs_6h,
        "frontend_qa_events": qa_events[-10:],
    }

    st_msg = await msg.reply_text("<b>🤖 AI soch raha hai…</b>", parse_mode=ParseMode.HTML)
    sys_prompt = (
        "You are DMRX ALERT Bot's built-in AI Copilot speaking concise, friendly Hinglish to the bot admin. "
        "You have live bot telemetry JSON below. Answer accurately using ONLY the live data. "
        "If the user asks you to perform a supported bot action, set 'action' to ONE of these exact values:\n"
        "- 'run_diag': run full Auto-QA /diag test\n"
        "- 'check_now': check prices of all active products now\n"
        "- 'remove_expired_keys': remove expired/0-credit ScraperAPI keys\n"
        "- 'set_interval': change check interval in minutes (put integer minutes in 'arg', e.g. '10')\n"
        "- 'list_alerts': show tracked watchlist\n"
        "- 'show_status': show bot status & server health\n"
        "- 'track_art_or_url': track a product URL or Ajio ART number (put URL or ART digits in 'arg')\n"
        "- 'none': just answer/explain without running an action\n\n"
        'Return ONLY valid JSON: {"reply": "<short Hinglish answer, max 160 words>", "action": "<action_name>", "arg": "<optional string>"}.\n\n'
        "LIVE BOT CONTEXT:\n" + json.dumps(ctx_obj, ensure_ascii=False)[:4200] + "\n\nUSER MESSAGE:\n" + user_query[:800]
    )
    payload = {
        "contents": [{"parts": [{"text": sys_prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 900, "responseMimeType": "application/json"},
    }
    tried = set()
    queue = list(_GEMINI_DEFAULT_MODELS)
    discovered = False
    raw_txt = ""
    last_err = ""
    async with httpx.AsyncClient(timeout=25.0) as cli:
        while queue:
            mdl = queue.pop(0)
            if mdl in tried:
                continue
            tried.add(mdl)
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent"
                r = await cli.post(url, json=payload, headers={"x-goog-api-key": g_key})
                if r.status_code != 200:
                    last_err = f"HTTP {r.status_code}"
                    _record_gemini_usage(0, mdl, last_err)
                    if r.status_code == 404 and not queue and not discovered:
                        discovered = True
                        for dm in await _discover_gemini_models_async(cli, g_key):
                            if dm not in tried:
                                queue.append(dm)
                    continue
                data = r.json()
                _tok = int((data.get("usageMetadata") or {}).get("totalTokenCount") or 0)
                _record_gemini_usage(_tok, mdl, "")
                raw_txt = _extract_gemini_text(data)
                if raw_txt:
                    break
            except Exception as exc:
                last_err = str(exc)[:80]

    if not raw_txt:
        await st_msg.edit_text(f"<b>⚠️ AI reply failed ({html.escape(last_err or 'no response')}).</b>", parse_mode=ParseMode.HTML)
        return

    reply_txt = raw_txt
    action = "none"
    arg = ""
    m = re.search(r"\{[\s\S]*\}", raw_txt)
    if m:
        try:
            obj = json.loads(m.group(0))
            reply_txt = str(obj.get("reply") or raw_txt).strip()
            action = str(obj.get("action") or "none").strip()
            arg = str(obj.get("arg") or "").strip()
        except Exception:
            pass

    kb_chat = InlineKeyboardMarkup([[
        styled_btn("🧪 Run /diag", callback_data="cfg:ai_diag", style="primary"),
        styled_btn("❌ Exit AI Chat", callback_data="cfg:ai_exit", style="danger"),
    ]])
    await st_msg.edit_text(
        f"<b>🤖 AI Copilot</b>\n<blockquote>{html.escape(reply_txt[:3400])}</blockquote>",
        parse_mode=ParseMode.HTML,
        reply_markup=kb_chat,
    )

    # Execute requested action cleanly
    try:
        if action == "run_diag":
            await cmd_diag(update, context)
        elif action == "check_now":
            await cmd_checknow(update, context)
        elif action == "list_alerts":
            await cmd_list(update, context)
        elif action == "show_status":
            await cmd_status(update, context)
        elif action == "set_interval":
            mins = int(re.sub(r"\D", "", arg) or "0")
            if 1 <= mins <= 1440:
                _idb = SessionLocal()
                try:
                    set_setting(_idb, "check_interval_min", str(mins))
                finally:
                    _idb.close()
                await msg.reply_text(f"<b>✅ Check interval updated to {mins} min!</b>", parse_mode=ParseMode.HTML)
        elif action == "remove_expired_keys":
            _kdb = SessionLocal()
            try:
                keys_now = _get_scraperapi_keys(_kdb)
                if keys_now:
                    details = await check_all_scraperapi_credits(keys_now)
                    active_k = [k for k, d in zip(keys_now, details) if bool(d.get("ok") and int(d.get("remaining") or 0) > 0)]
                    rem_c = len(keys_now) - len(active_k)
                    if rem_c > 0:
                        _save_scraperapi_keys(_kdb, active_k)
                        await msg.reply_text(f"<b>🧹 {rem_c} expired key(s) removed ({len(active_k)} active kept).</b>", parse_mode=ParseMode.HTML)
                    else:
                        await msg.reply_text(f"<b>✅ Sabhi {len(active_k)} ScraperAPI keys active hain — koi expired key nahi mili.</b>", parse_mode=ParseMode.HTML)
            finally:
                _kdb.close()
        elif action == "track_art_or_url" and arg:
            await handle_text(update, context, _override_text=arg)
    except Exception as act_exc:
        logger.warning("AI action %s failed: %s", action, act_exc)
        await msg.reply_text(f"<b>⚠️ Action <code>{html.escape(action)}</code> failed: {html.escape(str(act_exc)[:120])}</b>", parse_mode=ParseMode.HTML)


async def cmd_ai(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    msg = update.effective_message
    if not msg:
        return
    if not _is_admin(chat_id):
        await msg.reply_text("<b>🔒 Admin only command.</b>", parse_mode=ParseMode.HTML)
        return
    q_txt = " ".join(getattr(context, "args", None) or []).strip()
    if not q_txt:
        PENDING_INPUT[chat_id] = {"mode": "ai_chat"}
        await msg.reply_text(
            "<b>💬 AI COPILOT CHAT ON</b>\n"
            "<blockquote><b>Seedha apna sawal ya command likho (ya <code>/ai bot me kya error hai?</code> bhejo).\n"
            "Main live logs, timings, errors check karke bataunga aur bolne par bot actions bhi chalaunga.</b></blockquote>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[styled_btn("❌ Exit AI Chat", callback_data="cfg:ai_exit", style="danger")]]),
        )
        return
    await _handle_ai_chat_query(update, context, q_txt)


async def cmd_diag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    _msg_obj = update.effective_message
    if not _is_admin(chat_id):
        if _msg_obj:
            await _msg_obj.reply_text("<b>🔒 Admin only command.</b>", parse_mode=ParseMode.HTML)
        return
    st_msg = await _msg_obj.reply_text("<b>🧪 Auto-QA Diagnostics chal raha hai (DB · Search · Errors · Timings)…</b>", parse_mode=ParseMode.HTML)

    checks = {}
    g_key = ""
    s_keys = []
    proxies = []
    recent_db_errs = []

    # 1) DB Ping
    t0 = time.monotonic()
    _db = SessionLocal()
    try:
        from sqlalchemy import text as _sa_text
        _db.execute(_sa_text("SELECT 1"))
        checks["db_ping_ms"] = int((time.monotonic() - t0) * 1000)
        checks["db_status"] = "OK"
        s_keys = _get_scraperapi_keys(_db)
        proxies = _get_proxies(_db)
        checks["scraperapi_keys_count"] = len(s_keys)
        g_key = _get_gemini_api_key(_db)
        try:
            err_rows = (
                _db.query(ActivityLog)
                .filter(
                    ActivityLog.created_at >= _BOT_BOOT_UTC,
                    ActivityLog.status.in_(["ERROR", "ERR", "FAIL", "FAILED", "WARN", "WARNING"]),
                )
                .order_by(ActivityLog.id.desc())
                .limit(20)
                .all()
            )
            for er in err_rows:
                _ets = getattr(er, "created_at", None)
                _ets_s = _ets.astimezone(IST).strftime("%d %b %I:%M %p IST") if _ets else ""
                recent_db_errs.append({
                    "ts": _ets_s,
                    "type": str(getattr(er, "event_type", "")),
                    "status": str(getattr(er, "status", "")),
                    "detail": re.sub(r"key\s+[^|\s]+", "key [hidden]", str(getattr(er, "details", "") or ""), flags=re.I)[:140],
                })
        except Exception:
            pass
    except Exception as exc:
        checks["db_status"] = f"FAIL: {str(exc)[:80]}"
        checks["db_ping_ms"] = int((time.monotonic() - t0) * 1000)
    finally:
        _db.close()

    # 2) Live 1-page Ajio Search timing test
    t_s = time.monotonic()
    try:
        sr = await asyncio.wait_for(
            search_ajio_products(query="shoes", page_size=15, scraperapi_keys=s_keys, proxies=proxies, max_pages=1),
            timeout=18.0,
        )
        items = (sr.get("items") or []) if isinstance(sr, dict) else []
        checks["ajio_search_ms"] = int((time.monotonic() - t_s) * 1000)
        checks["ajio_search_items"] = len(items)
        checks["ajio_search_status"] = "OK" if items else "EMPTY"
    except Exception as exc:
        checks["ajio_search_ms"] = int((time.monotonic() - t_s) * 1000)
        checks["ajio_search_status"] = f"FAIL: {str(exc)[:80]}"

    # 3) Pull frontend/API auto-QA ring buffer
    qa_events = []
    try:
        import webapp_app as _wa
        qa_events = _wa.get_diag_snapshot(40)
    except Exception:
        pass

    js_errs = [e for e in qa_events if str(e.get("kind", "")).startswith("JS_")]
    api_errs = [e for e in qa_events if e.get("kind") == "API_ERR"]
    slow_apis = [e for e in qa_events if e.get("kind") == "SLOW_API"]

    payload_obj = {
        "self_test": checks,
        "counts": {
            "js_errors": len(js_errs),
            "api_errors": len(api_errs),
            "slow_apis": len(slow_apis),
            "db_err_rows": len(recent_db_errs),
        },
        "recent_js_errors": js_errs[-10:],
        "recent_api_errors": api_errs[-10:],
        "recent_slow_apis": slow_apis[-10:],
        "recent_db_errors": recent_db_errs[:10],
    }

    scorecard = (
        f"<b>🧪 DMRX AUTO-QA REPORT</b>\n"
        f"<blockquote><b>"
        f"DB Ping: {checks.get('db_status')} ({checks.get('db_ping_ms', 0)}ms)\n"
        f"Ajio Search: {checks.get('ajio_search_status')} ({checks.get('ajio_search_ms', 0)}ms · {checks.get('ajio_search_items', 0)} items)\n"
        f"Keys Active: {checks.get('scraperapi_keys_count', 0)}\n"
        f"JS/Button Errors: {len(js_errs)} · API Errors: {len(api_errs)} · Slow APIs (≥3s): {len(slow_apis)}"
        f"</b></blockquote>"
    )

    ai_txt = ""
    if g_key:
        ai_txt = await _run_ai_diag_summary(json.dumps(payload_obj, ensure_ascii=False), g_key)

    if ai_txt:
        out = scorecard + f"\n<b>🤖 AI Root-Cause Analysis</b>\n<blockquote>{html.escape(ai_txt)}</blockquote>"
    else:
        details_lines = []
        for e in (js_errs[-3:] + api_errs[-3:] + slow_apis[-3:]):
            details_lines.append(f"• [{e.get('ts')}] {e.get('kind')} {e.get('name')} ({e.get('ms')}ms): {e.get('detail')}")
        extra = ("\n" + html.escape("\n".join(details_lines))) if details_lines else "\n• Zero captured frontend/API bugs so far!"
        note = "" if g_key else "\n<i>(Tip: /geminikey set karke AI summary enable karein.)</i>"
        out = scorecard + f"\n<b>📋 Recent Events</b><blockquote>{extra}</blockquote>" + note

    await st_msg.edit_text(out[:3900], parse_mode=ParseMode.HTML)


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
        .concurrent_updates(32)
        .post_init(post_init)
        .build()
    )
    app.add_error_handler(_on_error)
    app.add_handler(CommandHandler("start", cmd_start, block=False))
    app.add_handler(CommandHandler("web", cmd_web, block=False))
    app.add_handler(CommandHandler("help", cmd_help, block=False))
    app.add_handler(CommandHandler("status", cmd_status, block=False))
    app.add_handler(CommandHandler("logs", cmd_logs, block=False))
    app.add_handler(CommandHandler("ai", cmd_ai, block=False))
    app.add_handler(CommandHandler("diag", cmd_diag, block=False))
    app.add_handler(CommandHandler("settings", cmd_settings, block=False))
    app.add_handler(CommandHandler("render", cmd_render, block=False))
    app.add_handler(CommandHandler("setkey", cmd_setkey, block=False))
    app.add_handler(CommandHandler("ocrkey", cmd_ocrkey, block=False))
    app.add_handler(CommandHandler("geminikey", cmd_geminikey, block=False))
    app.add_handler(CommandHandler("credits", cmd_credits, block=False))
    app.add_handler(CommandHandler("proxies", cmd_proxies, block=False))
    app.add_handler(CommandHandler("setlogo", cmd_setlogo, block=False))
    app.add_handler(CommandHandler("cancel", cmd_cancel, block=False))
    app.add_handler(CommandHandler("list", cmd_list, block=False))
    app.add_handler(CommandHandler("alerts", cmd_alerts, block=False))
    app.add_handler(CommandHandler("setfees", cmd_setfees, block=False))
    app.add_handler(CommandHandler("setinterval", cmd_setinterval, block=False))
    app.add_handler(CommandHandler("export_csv", cmd_export_csv, block=False))
    app.add_handler(CommandHandler("export_latex", cmd_export_latex, block=False))
    app.add_handler(CommandHandler("checknow", cmd_checknow, block=False))
    app.add_handler(CommandHandler("debug_last", cmd_debug_last, block=False))
    app.add_handler(CallbackQueryHandler(handle_callback, block=False))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document, block=False))
    app.add_handler(MessageHandler(filters.PHOTO, handle_tag_photo, block=False))
    app.add_handler(MessageHandler((filters.TEXT | filters.CAPTION) & ~filters.COMMAND, handle_text, block=False))

    start_monitor_ticker(app)

    logger.info("DMRX ALERT Telegram Bot started!")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
