"""Guided cookie-capture helper for the dashboard 'Login & Capture Cookies' flow.

Run this on a machine that has a real browser (Playwright Chromium installed).
It opens a headed browser at the given site URL, waits for the user to finish
logging in, then exports the browser's cookies to a JSON file that can be
imported back into the dashboard.

Usage:
    python services/cookie_login.py <site_url> [output_json] [--timeout SECONDS]

Example:
    python services/cookie_login.py https://search.google.com/search-console cookies_gsc.json
"""
import json
import os
import sys
import time


def _prompt_enter(msg):
    try:
        input(msg)
    except (EOFError, KeyboardInterrupt):
        pass


def capture(site_url, output_path="cookies_login.json", timeout=600):
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        print(f"Playwright is required: {exc}")
        return 1

    print("=" * 62)
    print(" Login & Capture Cookies")
    print("=" * 62)
    print(f"Opening: {site_url}")
    print("A real browser window will open. Log in to the site there.")
    print("When you are logged in and the account page is visible, return")
    print("here and press ENTER to export the cookies.")
    print("=" * 62)

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=False)
        except Exception as exc:
            print(f"Could not launch Chromium: {exc}")
            print("Install it once with:  python -m playwright install chromium")
            return 1
        context = browser.new_context()
        page = context.new_page()
        try:
            page.goto(site_url, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            print(f"Navigation warning: {exc}")

        _prompt_enter("Press ENTER once you have finished logging in... ")

        cookies = context.cookies()
        out = []
        for c in cookies:
            item = {
                "name": c.get("name"),
                "value": c.get("value"),
                "domain": c.get("domain"),
                "path": c.get("path", "/"),
                "httpOnly": bool(c.get("httpOnly", False)),
                "secure": bool(c.get("secure", False)),
            }
            if c.get("sameSite"):
                item["sameSite"] = c["sameSite"]
            exp = c.get("expires")
            if exp is not None and float(exp) > 0:
                item["expirationDate"] = float(exp)
            out.append(item)

        try:
            browser.close()
        except Exception:
            pass

    if not out:
        print("No cookies were captured. Did the login complete?")
        return 1

    with open(output_path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=2)

    print("=" * 62)
    print(f"Saved {len(out)} cookies to: {os.path.abspath(output_path)}")
    print("Now go back to the dashboard -> Session Cookies ->")
    print("'Login & Capture Cookies' -> Import and choose this file.")
    print("=" * 62)
    return 0


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    site = args[0] if len(args) > 0 else "https://search.google.com/search-console"
    outfile = args[1] if len(args) > 1 else "cookies_login.json"
    sys.exit(capture(site, outfile))
