import asyncio
import logging
import os
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse
from playwright.async_api import async_playwright, Browser, BrowserContext, Page, Playwright

from scraper import save_cookies

logger = logging.getLogger("ajiopulse-auth")


def _parse_playwright_proxy(proxy_url: str) -> Optional[Dict[str, str]]:
    p = (proxy_url or "").strip()
    if not p:
        return None
    if "://" not in p:
        p = f"http://{p}"
    parsed = urlparse(p)
    if not parsed.hostname or not parsed.port:
        return {"server": p}
    cfg: Dict[str, str] = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
    if parsed.username:
        cfg["username"] = parsed.username
    if parsed.password:
        cfg["password"] = parsed.password
    return cfg


class AjioLoginSession:
    def __init__(self, chat_id: int, proxy_url: str = ""):
        self.chat_id = chat_id
        self.proxy_url = (proxy_url or os.getenv("PROXY_URL", "")).strip()
        self.pw: Optional[Playwright] = None
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self.phone: str = ""
        self.step: str = "init"
        self._timeout_task: Optional[asyncio.Task] = None

    async def close(self):
        if self._timeout_task and not self._timeout_task.done():
            self._timeout_task.cancel()
        for obj in (self.context, self.browser):
            if obj:
                try:
                    await obj.close()
                except Exception:
                    pass
        if self.pw:
            try:
                await self.pw.stop()
            except Exception:
                pass
        self.pw = self.browser = self.context = self.page = None
        self.step = "closed"

    async def _auto_expire(self, seconds: int = 240):
        await asyncio.sleep(seconds)
        await self.close()
        ACTIVE_SESSIONS.pop(self.chat_id, None)

    async def start_and_send_otp(
        self, phone: str, fallback_proxies: Optional[List[str]] = None
    ) -> Tuple[bool, str, Optional[bytes], str]:
        """
        Opens Ajio and sends OTP. If fallback_proxies are provided, automatically tries
        each Indian proxy until one passes Akamai and sends OTP.
        Returns: (ok, message, screenshot_bytes, used_proxy)
        """
        self.phone = phone
        proxy_queue: List[str] = []
        if self.proxy_url:
            proxy_queue.append(self.proxy_url)
        for fp in (fallback_proxies or []):
            if fp and fp not in proxy_queue:
                proxy_queue.append(fp)
        if not proxy_queue:
            proxy_queue = [""]

        last_err = ""
        last_shot: Optional[bytes] = None

        for idx, cur_proxy in enumerate(proxy_queue[:4]):
            await self.close()
            self.proxy_url = cur_proxy
            try:
                self.pw = await async_playwright().start()
                launch_kwargs = {
                    "headless": True,
                    "args": [
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-blink-features=AutomationControlled",
                        "--disable-dev-shm-usage",
                    ],
                }
                pw_proxy = _parse_playwright_proxy(cur_proxy)
                if pw_proxy:
                    launch_kwargs["proxy"] = pw_proxy

                self.browser = await self.pw.chromium.launch(**launch_kwargs)
                self.context = await self.browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    ),
                    locale="en-IN",
                    timezone_id="Asia/Kolkata",
                    viewport={"width": 1366, "height": 900},
                    ignore_https_errors=True,
                )
                await self.context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
                self.page = await self.context.new_page()

                await self.page.goto("https://www.ajio.com/", wait_until="domcontentloaded", timeout=28000)
                await self.page.wait_for_timeout(3000)

                body_text = (await self.page.inner_text("body") or "").lower()
                if "access denied" in body_text or "reference #" in body_text or "errors.edgesuite.net" in body_text:
                    last_shot = await self.page.screenshot(type="png")
                    last_err = f"Akamai Access Denied on proxy {cur_proxy or 'Direct Cloud IP'}"
                    logger.info("Proxy attempt %d blocked: %s", idx + 1, last_err)
                    continue

                clicked_signin = False
                for sel in ("#loginAjio", "span#loginAjio", "text=Sign In / Join AJIO", "text=Sign In", ".login-form-trigger", "a[href*='login']"):
                    try:
                        loc = self.page.locator(sel).first
                        if await loc.is_visible(timeout=2500):
                            await loc.click()
                            clicked_signin = True
                            break
                    except Exception:
                        continue

                if not clicked_signin:
                    last_shot = await self.page.screenshot(type="png")
                    last_err = "Ajio Sign-In button nahi mila."
                    continue

                await self.page.wait_for_timeout(2000)

                entered_phone = False
                for sel in ("input[name='username']", "input[type='tel']", "input[placeholder*='Mobile']", "input[placeholder*='mobile']", "input.username"):
                    try:
                        loc = self.page.locator(sel).first
                        if await loc.is_visible(timeout=2500):
                            await loc.fill(phone)
                            entered_phone = True
                            break
                    except Exception:
                        continue

                if not entered_phone:
                    last_shot = await self.page.screenshot(type="png")
                    last_err = "Mobile number input box nahi mila."
                    continue

                await self.page.wait_for_timeout(800)

                for sel in ("input[type='submit']", "button[type='submit']", "input.login-btn", "button:has-text('Continue')", "input[value*='Continue']", "button:has-text('CONTINUE')"):
                    try:
                        loc = self.page.locator(sel).first
                        if await loc.is_visible(timeout=2000):
                            await loc.click()
                            break
                    except Exception:
                        continue

                await self.page.wait_for_timeout(3500)
                shot = await self.page.screenshot(type="png")
                self.step = "waiting_otp"
                self._timeout_task = asyncio.create_task(self._auto_expire(240))

                ip_note = f"\n🇮🇳 <b>Indian IP Used:</b> <code>{cur_proxy}</code>" if cur_proxy else ""
                return (
                    True,
                    f"📲 <b>+91 {phone}</b> par OTP bhej diya gaya hai!{ip_note}\nAb OTP reply karein (ya /cancel_login).",
                    shot,
                    cur_proxy,
                )
            except Exception as exc:
                if self.page:
                    try:
                        last_shot = await self.page.screenshot(type="png")
                    except Exception:
                        pass
                last_err = str(exc)
                logger.info("Proxy attempt %d error: %s", idx + 1, last_err)
                continue

        await self.close()
        return (
            False,
            f"❌ Sabhi Indian IPs ({len(proxy_queue[:4])}) par Ajio ne block/timeout kiya.\n"
            f"Last error: <code>{last_err[:180]}</code>\n\n"
            f"💡 <b>2 Best Options:</b>\n"
            f"1) ⚙️ Settings mein <b>🇮🇳 Auto-Find Free Indian IP</b> dobara tap karein (fresh IP pool milta hai).\n"
            f"2) Apne phone/PC ke Indian Jio/Airtel IP se <code>ajio_cookies.json</code> bhej dein (100% instant login!).",
            last_shot,
            "",
        )

    async def verify_otp_and_save(self, otp: str) -> Tuple[bool, str, Optional[bytes]]:
        if not self.page or not self.context:
            return False, "Login session expire ho gaya hai. Dobara /login karein.", None
        try:
            otp_entered = False
            for sel in ("input[name='otp']", "input[placeholder*='OTP']", "input[placeholder*='otp']", "input.otp-input", "input[type='tel']", "input[type='number']"):
                try:
                    locs = self.page.locator(sel)
                    cnt = await locs.count()
                    if cnt == 1 and await locs.first.is_visible(timeout=2000):
                        await locs.first.fill(otp)
                        otp_entered = True
                        break
                    elif cnt >= 4:
                        for i, ch in enumerate(otp[:cnt]):
                            await locs.nth(i).fill(ch)
                        otp_entered = True
                        break
                except Exception:
                    continue
            if not otp_entered:
                await self.page.keyboard.type(otp, delay=80)

            await self.page.wait_for_timeout(800)
            for sel in ("input[type='submit']", "button[type='submit']", "input[value*='START SHOPPING']", "input[value*='Start Shopping']", "button:has-text('START SHOPPING')", "button:has-text('Verify')", "button:has-text('Submit')"):
                try:
                    loc = self.page.locator(sel).first
                    if await loc.is_visible(timeout=2000):
                        await loc.click()
                        break
                except Exception:
                    continue

            await self.page.wait_for_timeout(4500)
            shot = await self.page.screenshot(type="png")
            cookies = await self.context.cookies()
            ajio_cookies = [c for c in cookies if "ajio.com" in c.get("domain", "")]
            save_cookies(ajio_cookies)
            await self.close()

            return (
                True,
                f"✅ <b>Ajio Login Complete!</b> ({len(ajio_cookies)} cookies saved). Ab Ajio links paste karein!",
                shot,
            )
        except Exception as exc:
            shot = None
            if self.page:
                try:
                    shot = await self.page.screenshot(type="png")
                except Exception:
                    pass
            await self.close()
            return False, f"OTP verify error: {exc}", shot


ACTIVE_SESSIONS: Dict[int, AjioLoginSession] = {}
