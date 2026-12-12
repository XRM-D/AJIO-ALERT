# AjioPulse Pro — Live Ajio Price, Stock, Size & Coupon Telegram Bot

## Key Features
- **Live Ajio Scraping (App + Web Links):** Supports `ajioapps.onelink.me`, `ajio.page.link`, `ajiio.in`, and `ajio.com` links (single or up to 25 bulk links).
- **Out-of-Stock Detection:** Automatically detects when all sizes are sold out and switches to a clean Out-of-Stock card with 1-tap restock alerts.
- **Exact Order Bill & Interactive Coupon Switcher:** Evaluates live scraped coupons, waives delivery fee when a coupon applies, applies ₹23 platform fee, and lets you switch coupons live.
- **Fast Web Screenshot:** Background pre-warm cache + parallel Playwright/ScraperAPI capture.
- **3-Step Smart Alert Wizard & Manager:** Set Price (`Any Price` or custom), Size (`All` or specific), and per-alert Check Interval (`5m` or custom), plus edit/pause/resume anytime.
- **Multi-API Key Pool (up to 25 keys) & Multi-Cookie Accounts:** Auto-rotates keys, checks live remaining credits in parallel, and stores both keys and cookies in PostgreSQL so redeploys never wipe data.
- **Live Monitor Status (`/status`):** Inspect background monitor health, last check timestamps, and OK/Error counts directly in Telegram.

## Permanent Render Free-Tier Setup
1. Set `TELEGRAM_BOT_TOKEN` in Render Environment Variables.
2. Create a free PostgreSQL database on [Neon.tech](https://neon.tech/) and paste its connection string into `DATABASE_URL` in Render Environment Variables (keeps API keys, cookies, watchlist, and alerts permanently across redeploys).
3. Add a free 5-minute HTTP monitor on [UptimeRobot](https://uptimerobot.com/) pointing to your Render URL (`https://<your-app>.onrender.com`) so Render never sleeps.
