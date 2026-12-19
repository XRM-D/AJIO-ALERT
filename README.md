# ⚡ PRICE ALERT

**PRICE ALERT** is a fast, multi-store Indian e-commerce price, stock, and coupon tracking Telegram bot with an integrated **Telegram Mini-App WebView** dashboard. Track live prices, real payable bills after coupons & fees, size restocks, colour variants, and interactive price history across **Ajio**, **Myntra**, **Flipkart**, and **Amazon India**.

---

## ✨ Features

### 🛍 Multi-Store Live Tracking
- **Supported Stores:** Ajio, Myntra, Flipkart, and Amazon India.
- **Smart Order Bill Calculator:** Automatically calculates **Selling Price − Best Coupon + Delivery & Platform Fees = Final Payable**.
- **Size & Stock Monitor:** Tracks exact available and out-of-stock sizes in real time.
- **Colour Variant Switcher:** Browse and switch between product colour variants directly inside the WebView detail sheet.

### 📷 Reliance Trends Tag Photo OCR & Ajio ART Scanner
- Send **single or bulk Reliance Trends in-store price tag photos** directly in Telegram chat to automatically extract **ART numbers** for Reliance Trends in-house products that are also sold online on Ajio (powered by OCR.Space Engine 2 → 1 fallback).
- Paste **Reliance Trends / Ajio ART numbers** directly in chat or inside the WebView **Search / + Track** bar to instantly check live Ajio pricing, coupons, and start tracking.

### 📱 Telegram Mini-App WebView (`/web`)
- **Deals / Watchlist:** Visual product cards with live prices, discounts, stock status, final payable bills, and quick actions.
- **Ajio Catalog & ART Search:** Search Ajio live with brand, gender, size, price range, and sort filters, plus 1-tap tracking.
- **Interactive Price History Charts:** View All-Time Low, All-Time High, Average Price, and zoomable historical price trends (`1D / 7D / 30D / 90D / ALL`).
- **Alerts Manager:** Create, edit, pause, resume, snooze, or delete price drop, size restock, and coupon alerts.
- **Activity & Render Health Logs:** Filterable activity feed, live RAM/DB health metrics, and `.txt` log export.
- **Admin Panel:** Manage IP API key pool, proxy pool, daily user credit limits, and user watchlists.

### 🔔 Smart Alerts & Background Monitor
- **Custom Triggers:** Target price drops, Any Drop, specific size restocks (e.g., `M, L` or `ALL`), new coupon alerts, and coupon removal alerts.
- **Flexible Speed:** Set per-product check intervals (`1 min` to `1440 min`) and optional **IST Quiet Hours (1 AM – 7 AM)** to save credits.
- **Zero-Waste Polling:** Only products with **Active** alerts are checked automatically in the background.

---

## 🤖 Telegram Commands

| Command | Description |
| :--- | :--- |
| `/start` | Open PRICE ALERT Home Dashboard |
| `/web` | Launch the Telegram Mini-App WebView (`🖥 WEB`) |
| `/list` | View your tracked product watchlist |
| `/alerts` | Manage active & paused price/stock/coupon alerts |
| `/status` | Check live background monitor health & stats |
| `/logs` | View bot activity logs, analytics, and `.txt` export |
| `/checknow` | Run an immediate live check across tracked products |
| `/settings` | Configure API keys, cookies, fees, and quiet hours |
| `/setkey` | Add IP API key(s) to the rotating pool |
| `/credits` | Check remaining credits across active API keys |
| `/ocrkey` | Set your free OCR.Space API key for tag photo scanning |
| `/proxies` | Manage and test proxy pool |
| `/setinterval` | Set default auto-check interval |
| `/setfees` | Customize delivery and platform fee calculations |
| `/diag` | Run live Health & Auto-QA diagnostics (Admin) |

---

## 🚀 How to Use

1. **Track by Link:** Send any Ajio, Myntra, Flipkart, or Amazon India product link directly to the bot (or tap **`+ Track`** in WebView).
2. **Track by Reliance Trends Tag Photo:** Send one or multiple Reliance Trends in-store tag photos — the bot extracts the ART code and fetches the matching product's live Ajio online price, sizes & coupons automatically.
3. **Track by ART Number:** Paste a 9–12 digit ART code (e.g., `443118128009`) in chat or WebView Search.
4. **Set an Alert:** Open any product card → tap **`Set Alert`** → choose your target price, size(s), coupon triggers, and check interval.
5. **Open Dashboard:** Use `/web` and tap **`🖥 WEB`** to manage watchlist, charts, alerts, and search in one place.

---

## 🛠 Project Structure

| File | Role |
| :--- | :--- |
| `bot.py` | Telegram bot handlers, command menus, OCR tag scanner, background monitor, and alert engine |
| `scraper.py` | Multi-store scraping engine (Ajio, Myntra, Flipkart, Amazon), coupon parser, and rotating IP API pool |
| `database.py` | SQLAlchemy models & connection pool (PostgreSQL primary with automatic SQLite fallback) |
| `webapp_app.py` | Telegram Mini-App HTTP API server and single-page WebView frontend |
| `webapp_views.py` | Interactive price history chart engine, caching, and standalone chart views |

---

## ⚙️ Deployment & Environment Variables

Designed for **Render** (Python 3.11+) with **PostgreSQL** (Neon / Render Postgres).

| Variable | Required | Description |
| :--- | :---: | :--- |
| `TELEGRAM_BOT_TOKEN` | Yes | Bot token from `@BotFather` |
| `DATABASE_URL` | Recommended | PostgreSQL connection URL (falls back to local SQLite if unset) |
| `WEBAPP_BASE_URL` | Yes (for WebView) | Public HTTPS URL of your deployment (e.g., `https://your-app.onrender.com`) |
| `ADMIN_CHAT_ID` | Yes | Telegram numeric user ID for admin controls & diagnostics |
| `PORT` | Auto | Web server port (default `10000` on Render) |

### Run Locally
```bash
pip install -r requirements.txt
python bot.py
```
