"""
Interactive In-Bot Ajio OTP Login Manager (Playwright)
------------------------------------------------------
Allows the Admin to log in to Ajio directly inside Telegram:
  1. Send 10-digit mobile number -> Playwright opens ajio.com & triggers OTP
  2. Send received OTP -> Playwright enters OTP, verifies login & saves ajio_cookies.json
"""

import asyncio
import logging
from typing import Dict, Optional, Tuple
from playwright.async_api import async_playwright, Browser, BrowserContext, Page, Playwright

from scraper import save_cookies

logger = logging.getLogger("ajiopulse-auth")


class AjioLoginSession:
    def __init__(self, chat_id: int):
        self.chat_id = chat_id
        self.pw: Optional[Playwright] = None
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None
        self.phone: str = ""
        self.step: str = "init"  # init -> waiting_otp -> done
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
        logger.info("Auto-closing expired Ajio login session for chat %s", self.chat_id)
        await self.close()
        ACTIVE_SESSIONS.pop(self.chat_id, None)

    async def start_and_send_otp(self, phone: str) -> Tuple[bool, str, Optional[bytes]]:
        """
        Opens ajio.com in headless Chromium with stealth flags, enters 10-digit phone,
        clicks Continue to trigger OTP, and returns (ok, message, optional_screenshot_png).
        """
        self.phone = phone
        try:
            self.pw = await async_playwright().start()
            self.browser = await self.pw.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-dev-shm-usage",
                ],
            )
            self.context = await self.browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                locale="en-IN",
                timezone_id="Asia/Kolkata",
                viewport={"width": 1366, "height": 900},
            )
            await self.context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
            self.page = await self.context.new_page()

            await self.page.goto("https://www.ajio.com/", wait_until="domcontentloaded", timeout=35000)
            await self.page.wait_for_timeout(3000)

            body_text = (await self.page.inner_text("body") or "").lower()
            if "access denied" in body_text or "reference #" in body_text:
                shot = await self.page.screenshot(type="png")
                await self.close()
                return (
                    False,
                    "Ajio ne Render ke cloud IP par 'Access Denied' (Akamai block) dikhaya. "
                    "Agar ye baar-baar aaye toh PC/Kiwi Browser se `ajio_cookies.json` bhejein ya `QUICKCOMMERCE_API_KEY` use karein.",
                    shot,
                )

            # Click Sign In / Join AJIO button
            clicked_signin = False
            for sel in (
                "#loginAjio",
                "span#loginAjio",
                "text=Sign In / Join AJIO",
                "text=Sign In",
                ".login-form-trigger",
                "a[href*='login']",
            ):
                try:
                    loc = self.page.locator(sel).first
                    if await loc.is_visible(timeout=2500):
                        await loc.click()
                        clicked_signin = True
                        break
                except Exception:
                    continue

            if not clicked_signin:
                shot = await self.page.screenshot(type="png")
                await self.close()
                return False, "Ajio Sign-In button page par nahi mila (screenshot neeche hai).", shot

            await self.page.wait_for_timeout(2000)

            # Enter 10-digit mobile number
            entered_phone = False
            for sel in (
                "input[name='username']",
                "input[type='tel']",
                "input[placeholder*='Mobile']",
                "input[placeholder*='mobile']",
                "input.username",
            ):
                try:
                    loc = self.page.locator(sel).first
                    if await loc.is_visible(timeout=2500):
                        await loc.fill(phone)
                        entered_phone = True
                        break
                except Exception:
                    continue

            if not entered_phone:
                shot = await self.page.screenshot(type="png")
                await self.close()
                return False, "Mobile number input box nahi mila (screenshot neeche hai).", shot

            await self.page.wait_for_timeout(800)

            # Click Continue button
            for sel in (
                "input[type='submit']",
                "button[type='submit']",
                "input.login-btn",
                "button:has-text('Continue')",
                "input[value*='Continue']",
                "button:has-text('CONTINUE')",
            ):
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

            return (
                True,
                f"📲 <b>+91 {phone}</b> par OTP request bhej di gayi hai!\n"
                "Ab apna <b>OTP</b> (sirf digits, e.g. <code>1234</code> ya <code>123456</code>) yahan reply karein.\n"
                "<i>(Cancel karne ke liye /cancel_login bhejein)</i>",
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
            return False, f"Ajio login error: {exc}", shot

    async def verify_otp_and_save(self, otp: str) -> Tuple[bool, str, Optional[bytes]]:
        """Enters OTP into Ajio's verification box, submits, and saves logged-in session cookies."""
        if not self.page or not self.context:
            return False, "Login session expire ho gaya hai. Dobara /login karein.", None

        try:
            # Handle either single OTP input or multi-box OTP inputs
            otp_entered = False
            for sel in (
                "input[name='otp']",
                "input[placeholder*='OTP']",
                "input[placeholder*='otp']",
                "input.otp-input",
                "input[type='tel']",
                "input[type='number']",
            ):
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
                # Fallback: type directly into focused element
                await self.page.keyboard.type(otp, delay=80)

            await self.page.wait_for_timeout(800)

            # Click Start Shopping / Verify / Submit
            for sel in (
                "input[type='submit']",
                "button[type='submit']",
                "input[value*='START SHOPPING']",
                "input[value*='Start Shopping']",
                "button:has-text('START SHOPPING')",
                "button:has-text('Verify')",
                "button:has-text('Submit')",
            ):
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
                f"✅ <b>Ajio Account Login Complete!</b>\n"
                f"🔐 <b>{len(ajio_cookies)} session cookies</b> save ho gayi hain.\n"
                f"Ab koi bhi Ajio link paste karke live price &amp; coupons track karein!",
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
            return False, f"OTP verify karte waqt error aaya: {exc}", shot


# Active in-memory login sessions keyed by Telegram chat_id
ACTIVE_SESSIONS: Dict[int, AjioLoginSession] = {}
