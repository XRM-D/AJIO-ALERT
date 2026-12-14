# DMRX ALERT — Multi-Platform Indian E-Commerce Price, Stock & Alert Bot

**DMRX ALERT** is a lightweight, production-ready Telegram bot and Telegram Mini-App (WebView) for tracking live prices, sizes, colour variants, coupons, and multi-month price history across **Ajio, Myntra, Flipkart, and Amazon India** — engineered to run reliably on **Render Free Tier (512 MB RAM)** with **Neon PostgreSQL**.

---

## Key Features

### 1. Multi-Platform Live Tracking
- **4 Major Stores Supported:** Ajio (`ajio.com`, `ajioapps.onelink.me`, `ajio.page.link`, `ajiio.in`), Myntra, Flipkart, and Amazon India.
- **Single & Bulk Tracking:** Paste 1 or up to 25 product links at once with automatic store detection and live scrape duration (`⚡ X.Xs`) displayed on every card.
- **Colour Variants & Live Sync:** Automatically extracts real colour variant names (e.g., `Red`, `Black`, `White`), lets you inspect or track all colours live, and syncs discovered colour names across sibling products in the database.
- **Out-of-Stock Detection:** Detects sold-out items and unavailable sizes, switching to a clean restock-alert layout automatically.
- **Final Payable Bill & Coupon Switcher:** Calculates real payable totals including applicable coupons, platform fees, and delivery fees, with 1-tap coupon switching.

### 2. Telegram Mini-App WebView (`/app` & `/history`)
- **Editorial Paper UI + 1-Tap Dark Mode:** Clean Swiss-minimalist light theme with an instant `🌙 Dark / ☀️ Light` toggle synced across `/app` and `/history` via `localStorage` and Telegram theme headers.
- **Owner-Only Access Gate:** WebView toggle (`/start` → `Web View: ON/OFF`) and `/api/*` endpoints are locked to the Owner/Admin, verified with official Telegram `initData` HMAC-SHA256 signatures.
- **Instant-Render Price History (`/history` + `/history_data`):** Opens in `<50ms` with a live percentage progress bar (`0% → 100%`) while fetching multi-month historical price data asynchronously — displaying interactive SVG charts (`7D / 30D / 90D / ALL`), touch scrubber, **All-Time Low (ATL)**, **All-Time High (ATH)**, **Average Price**, and cross-store comparisons.
- **Full Control Center in WebView:** Manage Deals, Live Refresh, Bulk Track, Alerts (Edit, Pause/Resume, Snooze 6h, Bulk Pause/Resume), Quiet Hours, Affiliate Links, Loot Channel Auto-Post, Global Check Interval, ScraperAPI Key Pool, Proxy Pool, User Approvals & Daily Limits, and Live Logs (`Copy .txt` + Clear).

### 3. Smart Alerts & Automation
- **Custom Alert Conditions:** Target price (`≤ ₹X` or any price drop), specific size or `ALL`, and per-alert check intervals (`5m / 15m / 30m / 60m`).
- **Noise Control:** 6-hour alert snooze, bulk pause/resume, and configurable **Quiet Hours (1 AM – 7 AM IST)**.
- **Loot Channel & Affiliate Support:** Optional automatic deal broadcasting for ATL / high-discount drops and affiliate link wrapping.

### 4. Resilient Scraping & Persistence
- **Multi-Key ScraperAPI Pool:** Store and auto-rotate multiple ScraperAPI keys with credit tracking and expiry awareness.
- **Proxy Pool & Session Cookies:** Add, test, prune dead proxies, and switch active session cookies directly from Telegram or WebView.
- **PostgreSQL Persistence:** All tracked products, price snapshots, alerts, users, API keys, proxies, and settings persist across Render redeploys via Neon PostgreSQL (with SQLite fallback for local testing).

---

## Project Structure

```text
.
├── bot.py             # Telegram bot handlers, scheduler, HTTP server (/app, /history, /history_data, /api/*)
├── webapp_app.py      # Owner-only Telegram Mini-App (/app) UI & HMAC-verified JSON API
├── webapp_views.py    # Interactive Price History (/history) & Watchlist (/dashboard) views + 4-tier history fetcher
├── multi_scraper.py   # Unified Flipkart, Myntra, Amazon India & cross-store parsers
├── scraper.py         # Dedicated Ajio scraper, key rotation & proxy helpers
├── database.py        # SQLAlchemy models (Product, PriceSnapshot, Alert, UserWatch, BotUser, BotSetting, ActivityLog)
├── Dockerfile         # Lightweight container build for Render
├── render.yaml        # Render web service blueprint
└── requirements.txt   # Python dependencies
```

---

## Commands

| Command | Description |
| :--- | :--- |
| `/start` | Open Home Menu (includes Owner-only `Open DMRX App` & `Web View: ON/OFF` toggle) |
| `/list` | View tracked watchlist across stores |
| `/alerts` | Manage active price & restock alerts |
| `/checknow` | Trigger an immediate live check |
| `/status` | View bot health, tracked counts & credit status |
| `/settings` | Configure Quiet Hours, Affiliate, Loot Channel, API Keys, Proxies & Cookies |
| `/setinterval` | Set global background check speed |
| `/setfees` | Configure delivery & platform fee estimator |
| `/setkey` / `/proxies` | Manage ScraperAPI keys & proxy pool |
| `/logs` | Inspect & export recent activity logs |
| `/export_csv` / `/export_latex` | Export watchlist as CSV or LaTeX report |

---

## Deployment (Render Free Tier + Neon PostgreSQL)

1. **Fork / Push** this repository to GitHub and create a new **Web Service** on [Render](https://www.google.com/search?q=https%3A%2F%2Frender.com%2F) (Docker or Python runtime, `PORT=10000`).
2. **Create a Free PostgreSQL Database** on [Neon](https://www.google.com/search?q=https%3A%2F%2Fneon.tech%2F) and copy its connection string.
3. **Set Environment Variables** in Render:
   - `TELEGRAM_BOT_TOKEN` — Your bot token from `@BotFather`
   - `ADMIN_TELEGRAM_ID` — Your numeric Telegram user ID (Owner/Admin)
   - `DATABASE_URL` — Your Neon PostgreSQL connection string (`postgresql://...`)
   - `WEBAPP_BASE_URL` — Your public Render URL (`https://<your-app>.onrender.com`)
   - `SCRAPER_API_KEY` *(optional)* — Initial ScraperAPI key(s) (can also be managed inside the bot/WebView)
4. **Keep Render Awake:** Add a free 5-minute HTTP monitor on [UptimeRobot](https://www.google.com/search?q=https%3A%2F%2Fuptimerobot.com%2F) pointing to `https://<your-app>.onrender.com/health`.
