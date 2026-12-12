"""
AjioPulse One-Time Account Login Helper
---------------------------------------
Run once on your PC/Laptop:
    python login_helper.py

1. Real Chrome opens ajio.com.
2. Log in normally with your mobile number + OTP.
3. Press ENTER in terminal -> saves `ajio_cookies.json`.
4. Send `ajio_cookies.json` directly to your Telegram Bot (as a file)
   OR paste its contents into Render's `AJIO_COOKIES_JSON` env var!
"""

import json
from playwright.sync_api import sync_playwright

OUTPUT_FILE = "ajio_cookies.json"


def main():
    print("Opening Ajio in Chrome...")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(locale="en-IN", viewport={"width": 1280, "height": 860})
        page = context.new_page()
        page.goto("https://www.ajio.com/", wait_until="domcontentloaded")

        print("\n============================================================")
        print("1. Click 'Sign In / Join AJIO' in the browser.")
        print("2. Log in using your Mobile Number + OTP.")
        print("3. Once logged in, return here and press ENTER.")
        print("============================================================\n")
        input("Press ENTER after Ajio login is complete... ")

        cookies = [c for c in context.cookies() if "ajio.com" in c.get("domain", "")]
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            json.dump(cookies, f, indent=2)

        print(f"\nSaved {len(cookies)} Ajio session cookies to {OUTPUT_FILE}!")
        print("Now send this file directly to your Telegram Bot (as Admin) to activate authenticated scraping!")
        browser.close()


if __name__ == "__main__":
    main()
