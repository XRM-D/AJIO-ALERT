# AjioPulse Telegram Bot — All-in-One Ajio Price, Size, Coupon & Final Bill Bot

Everything runs inside **Telegram** — no frontend hosting needed!

## Features Included
- **Single & Bulk Link Tracking:** Paste 1 or up to 25 Ajio links in a single message.
- **1-Year & 2-Year Price History Graphs:** Retains up to 730 days of snapshots and sends dark-mode PNG graphs (`30D`, `90D`, `1 Year`, `2 Year`) right in Telegram.
- **Ajio Account OTP Login (Cookies):** Run `python login_helper.py` once on your PC, log in with OTP, and send `ajio_cookies.json` directly to your bot in Telegram — unlocks easier scraping + account-eligible coupons.
- **Final Checkout Bill Calculator:** Calculates **MRP → Selling Price → Best Coupon Savings → Delivery Charge (Free above threshold) → Platform/Convenience Fee (₹19 default) → Final Payable ₹**. Update fees anytime with `/setfees 99 799 19`.
- **Instant Alerts:** Price Drop Alerts (custom ₹ or `-10%` / `-20%` / `All-Time Low`) & Out-of-Stock **Size Restock Alerts**.
- **Exports:** `/export_csv` and `/export_latex` (`.tex` report).

---

## Step 1: Local Setup & Ajio Account Login (5 Minutes)

```bash
python -m venv venv
# Windows: venv\Scripts\activate
# Mac/Linux: source venv/bin/activate
pip install -r requirements.txt
playwright install chromium
cp .env.example .env
```

1. Message **@BotFather** on Telegram (`/newbot`) → paste token into `TELEGRAM_BOT_TOKEN` in `.env`.
2. Message **@userinfobot** → paste your numeric ID into `ADMIN_TELEGRAM_ID` in `.env`.
3. Run once on your PC to save your logged-in Ajio session cookies:
   ```bash
   python login_helper.py
   ```
4. Start the bot locally:
   ```bash
   python bot.py
   ```

---

## Step 2: Free Deploy on Render (24/7 Cloud Hosting)

1. Create a free PostgreSQL database on **Supabase** (so your 2-year price history never resets) and copy its `DATABASE_URL`.
2. Push this folder to a **private GitHub repo** (never push `.env` or `ajio_cookies.json`).
3. On **Render.com** → **New +** → **Web Service** → select your repo → **Runtime: Docker**.
4. Add Environment Variables: `TELEGRAM_BOT_TOKEN`, `ADMIN_TELEGRAM_ID`, `DATABASE_URL`, and `AJIO_COOKIES_JSON` (or simply send `ajio_cookies.json` directly to your bot in Telegram after deploy!).
5. Done! The bot includes a built-in health server on `$PORT` so it runs smoothly on Render's free Docker Web Service.
