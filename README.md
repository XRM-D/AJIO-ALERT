# DMRX ALERT 🚀

Multi-platform Indian e-commerce price, stock & coupon alert bot (**Ajio, Myntra, Flipkart, Amazon India**) with an integrated **Telegram Mini-App** (`/app`, `/history`, `/dashboard`), deployed on **Render Free Tier (512 MB RAM, 0.1 vCPU)** with **PostgreSQL (Neon)** / SQLite fallback.

- **Current Build:** `v57 · 18 Dec 2026 · 08:42 PM IST`
- **Repository:** `https://github.com/XRM-D/AJIO-ALERT`
- **Live URL:** `https://ajio-alert.onrender.com`

---

## ✨ Key Features

- **Multi-Platform Live Tracking:** Ajio, Myntra, Flipkart, and Amazon India product URLs (up to 25 links at once).
- **100% Non-AI Fast Tag Photo Scanner (OCR.Space):**
  - Send any Reliance / Ajio clothing or footwear tag photo (compressed **or** File/Document image).
  - Resizes to crisp `680px` JPEG (`q=76`), calls **OCR.Space Engine 2** (with Engine 1 orientation/scale fallback) — **0 MB extra RAM**, ~1.5–3.4s typical scan time.
  - Free tier quota: **25,000 requests/month** (500 req/day per IP, 1 MB max file size).
  - Smart regex extracts **only** the 9–12 digit `ART` number (`O→0`, `I/L→1` typo correction) and immediately hands it off to Ajio search & tracking.
- **Direct Ajio Number / ART Search:**
  - Paste any 12-digit or 9-digit Ajio code (e.g. `443118128009`) in Telegram chat or Mini-App Live Search.
  - Handles Ajio `/api/search` direct **`redirect`** / **`keywordRedirectUrl`** JSON responses (`/p/443118128_stone`) plus 9-digit base search fallback.
- **Auto-QA & Diagnostics (No AI):**
  - Live `DB Ping`, `Ajio Search` latency test, active ScraperAPI key count, and ring-buffer telemetry for frontend `JS_*` errors, `API_ERR` (`>=400`), and `SLOW_API` (`>=3000ms`).
  - Accessible via **`/diag`**, Bot Settings → **`📷 OCR & Auto-QA`**, and Mini-App Admin → **`📷 OCR`**.
- **ScraperAPI Pool & Cost Control:**
  - Manage keys in-bot (`Remove Expired Keys` only — never clears active keys accidentally).
  - Key names/suffixes are **never** printed in Render logs or Activity Feed.
- **Dynamic Coupon & Bill Engine:**
  - Evaluates all eligible scraped coupons and picks the highest ₹ discount automatically.
  - No hardcoded coupon overrides; accurate final payable bill calculation.
- **Telegram Mini-App (`/app`, `/history`, `/dashboard`):**
  - Theme synced across Paper / Quant / Swiss × Light / Dark.
  - Live load-time toasts (`⚡/🐢/❌`), silent Page-1 Logs auto-refresh, white-label price history chart (no BuyHatke branding).
  - Clean `Copy Logs` exporting formatted Activity Feed rows.

---

## 🤖 Telegram Slash Commands

| Command | Description |
| :--- | :--- |
| `/start` | Open DMRX ALERT Dashboard |
| `/web` | Open DMRX ALERT WebView Directly |
| `/diag` | Run Full Auto-QA Diagnostics (Admin) |
| `/ocrkey` | Set / Reset Free OCR.Space Key for Tag Scan (Admin) |
| `/list` | My Tracked Watchlist |
| `/alerts` | Manage Alerts (Price, Size, Time) |
| `/status` | Live Monitor Health |
| `/logs` | Bot Activity, Sites & Credit Logs |
| `/checknow` | Check All Tracked Products Live |
| `/settings` | Settings (API Keys, OCR & Auto-QA, Cookies, Fees) |
| `/setkey` | Add ScraperAPI Key(s) to Pool (Admin) |
| `/credits` | Check Credits of All API Keys (Admin) |
| `/proxies` | Manage & Test Proxy Pool (Admin) |
| `/setinterval` | Set Default Auto-Check Speed |
| `/setfees` | Set Delivery & Platform Fees |
| `/debug_last` | Inspect Last Live Fetch Debug (Admin) |

*(All Gemini AI commands — `/ai` and `/geminikey` — and AI panels have been completely removed in `v55`.)*

---

## ⚙️ Environment Variables

| Variable | Required | Purpose |
| :--- | :---: | :--- |
| `TELEGRAM_BOT_TOKEN` | Yes | Telegram Bot API token |
| `DATABASE_URL` | Recommended | PostgreSQL URL (Neon); falls back to SQLite if unset |
| `ADMIN_CHAT_ID` | Yes | Admin Telegram chat ID for protected commands |
| `RENDER_EXTERNAL_URL` | Auto on Render | Base URL for Mini-App / health server |
| `OCRSPACE_API_KEY` | Optional | Free OCR.Space API key (can also be set in-bot via `/ocrkey`; falls back to `helloworld` demo key) |

---

## 🚀 Deploy on Render (Upload-Only Files)

Upload these files to the repo root (`main` branch):
1. `bot.py`
2. `database.py`
3. `scraper.py`
4. `webapp_app.py`
5. `webapp_views.py`
6. `README.md`

After Render redeploys, Telegram automatically updates the `/` command menu on startup (`post_init`). If your phone still shows old cached commands, close and reopen the chat (or restart Telegram).

---

## 📝 Recent Changelog

- **`v57` (18 Dec 2026):** Full 5-file AST & leftover-AI audit fixes — fixed `webapp_app.py` `NameError: name 'os' is not defined` inside `GET /api/admin/ocr_stats`, restored `_BOT_BOOT_UTC` for `/diag`, removed dead `sub_ai` callback code & unused `_record_gemini_usage`/`_get_gemini_stats`/`_get_gemini_api_key` helpers, and fixed the OCR key save toast message.
- **`v56` (18 Dec 2026):** Fixed silent photo-scan `NameError` caused by removed `_fmt_pbar` / semaphore symbols in `v55`. Added `_OCR_SEM = asyncio.Semaphore(5)` for smooth **bulk photo** scanning (up to 5 photos in parallel safely on 512 MB RAM).
- **`v55` (18 Dec 2026):** Completely removed Gemini AI from Bot, Mini-App WebView, backend APIs, `/ai`, `/geminikey`, and `/diag`. Replaced with **`📷 OCR & Auto-QA`** panel (`cfg:ocr_menu`) and Admin **`📷 OCR`** tab (`admin/ocr_stats`, `admin/ocr_key`). Added this up-to-date `README.md`.
- **`v54`:** Turbo-tuned OCR.Space Engine 2 (`680px` JPEG `q=76`, `detectOrientation=false`, `scale=false`) and made Telegram progress edits non-blocking (`asyncio.create_task`).
- **`v53`:** Added `/ocrkey` in-bot command with auto-delete security.
- **`v52`:** Replaced Gemini Vision photo scanner with 100% non-AI OCR.Space Engine 2 → 1 + strict `ART` regex (`O→0`, `I/L→1` typo fix).
- **`v49`:** Fixed Ajio `/api/search` direct **`redirect`** / **`keywordRedirectUrl`** key parsing (verified via Termux on `443118128009 → /p/443118128_stone`).
- **`v48`:** Added multi-photo handling and direct Ajio search redirect parsing.
- **`v47`:** Digits-only tag scan display & search (removed extra ART/size/color/MRP labels).
- **`v45`:** Filtered `/diag` DB errors to current deploy boot time (`_BOT_BOOT_UTC`).
- **`v44`:** Added image-document routing to tag scanner and `%` progress bar.
