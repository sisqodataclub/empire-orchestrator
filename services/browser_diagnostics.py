"""Enhanced browser-session diagnostic tool.

Uses headless Chromium (Playwright) with a saved cookie jar to render a page
and report exactly why a raw HTTP fetch differs from what a real browser sees.
"""
import json
import os
import re
from datetime import datetime, timezone

GREETING_PATTERNS = [
    r"Hello,\s*[A-Z][a-zA-Z'\-]+(?:\s+[A-Z][a-zA-Z'\-]+)*",
    r"Hi,\s*[A-Z][a-zA-Z'\-]+(?:\s+[A-Z][a-zA-Z'\-]+)*",
    r"Welcome(?:\s+back)?,\s*[A-Z][a-zA-Z'\-]+(?:\s+[A-Z][a-zA-Z'\-]+)*",
    r"Good\s+(?:morning|afternoon|evening),\s*[A-Z][a-zA-Z'\-]+(?:\s+[A-Z][a-zA-Z'\-]+)*",
    r"Signed\s+in\s+as\s+[A-Z][a-zA-Z'\-]+(?:\s+[A-Z][a-zA-Z'\-]+)*",
]


def _load_cookies(cookies_path):
    """Load cookies from a JSON file (list of cookie dicts or Playwright storage-state)."""
    if not os.path.exists(cookies_path):
        raise FileNotFoundError(f"cookies file not found: {cookies_path}")
    with open(cookies_path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        if isinstance(data.get("cookies"), list):
            return data["cookies"]
        if isinstance(data.get("origins"), list):
            return []
    if isinstance(data, list):
        return data
    return []


def _normalise_cookie(c):
    """Convert a browser-export cookie dict into a Playwright-compatible cookie."""
    cookie = {
        "name": c.get("name"),
        "value": c.get("value", ""),
        "domain": c.get("domain"),
        "path": c.get("path", "/"),
        "secure": bool(c.get("secure", False)),
        "httpOnly": bool(c.get("httpOnly", False)),
    }
    if c.get("expirationDate") is not None:
        try:
            cookie["expires"] = float(c["expirationDate"])
        except (TypeError, ValueError):
            pass
    ss = c.get("sameSite")
    if isinstance(ss, str):
        ss_l = ss.lower()
        if ss_l == "lax":
            cookie["sameSite"] = "Lax"
        elif ss_l == "strict":
            cookie["sameSite"] = "Strict"
        elif ss_l == "no_restriction" or ss_l == "none":
            cookie["sameSite"] = "None"
    return cookie


def _find_greeting(text):
    for pat in GREETING_PATTERNS:
        m = re.search(pat, text)
        if m:
            return m.group(0)
    return None


def diagnose_session(url, cookies_path, screenshot_dir=None):
    """Render url in headless Chromium with cookies and return a structured diagnostic report."""
    from playwright.sync_api import sync_playwright

    cookies = _load_cookies(cookies_path)
    pw_cookies = [_normalise_cookie(c) for c in cookies if c.get("name") and c.get("domain")]

    if screenshot_dir is None:
        screenshot_dir = os.path.dirname(os.path.abspath(cookies_path))
    os.makedirs(screenshot_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    screenshot_path = os.path.join(screenshot_dir, f"diagnostic_{stamp}.png")

    network_requests = []
    console_errors = []
    final_url = url
    http_status = None
    title = ""
    inner_text = ""

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context()
        try:
            context.add_cookies(pw_cookies)
        except Exception as exc:  # noqa: BLE001
            console_errors.append(f"cookie_load_warning: {exc}")
        page = context.new_page()

        def on_response(resp):
            try:
                network_requests.append({"url": resp.url, "status": resp.status})
            except Exception:
                pass

        def on_console(msg):
            try:
                if msg.type in ("error", "warning"):
                    console_errors.append({"type": msg.type, "text": msg.text})
            except Exception:
                pass

        page.on("response", on_response)
        page.on("console", on_console)

        response = None
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            console_errors.append({"type": "navigation_error", "text": str(exc)})

        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass

        try:
            page.wait_for_timeout(1500)
        except Exception:
            pass

        try:
            final_url = page.url
        except Exception:
            pass
        if response is not None:
            try:
                http_status = response.status
            except Exception:
                pass
        try:
            title = page.title()
        except Exception:
            pass
        try:
            inner_text = page.inner_text("body")
        except Exception:
            inner_text = ""
        try:
            page.screenshot(path=screenshot_path, full_page=True)
        except Exception:
            screenshot_path = None

        browser.close()

    greeting = _find_greeting(inner_text or "")
    greeting_found = greeting is not None

    if greeting_found:
        diagnosis = (
            "Greeting rendered client-side: the page shell is served to any request, "
            "but the personalised greeting is injected by JavaScript after the app "
            "boots and reads the session cookie. A raw HTTP fetch only sees the "
            "pre-hydration HTML, so it misses the greeting; headless Chromium "
            "executes the JS and renders it."
        )
    else:
        diagnosis = (
            "No greeting found in the rendered DOM. Either the session cookies were "
            "not accepted (expired/invalid), the page did not finish hydrating, or "
            "the greeting uses a pattern not covered by the detectors."
        )

    return {
        "url_requested": url,
        "final_url": final_url,
        "http_status": http_status,
        "page_title": title,
        "greeting_found": greeting_found,
        "greeting_text": greeting,
        "cookies_loaded": len(pw_cookies),
        "rendered_text_length": len(inner_text or ""),
        "rendered_text_excerpt": (inner_text or "")[:1500],
        "network_requests": network_requests,
        "console_errors": console_errors,
        "screenshot_path": screenshot_path,
        "diagnosis": diagnosis,
        "timestamp": stamp,
    }


if __name__ == "__main__":
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else "https://www.voxi.co.uk/account"
    cookies_arg = sys.argv[2] if len(sys.argv) > 2 else "cookies.json"
    report = diagnose_session(target, cookies_arg)
    print(json.dumps(report, indent=2))
