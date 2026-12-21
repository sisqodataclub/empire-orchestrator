# tools/web_tools.py
#
# Reusable web search + fetch tools callable by any agent.
#
# internet_search: re-exported from tools/internet_search_tool.py
#   (MWMBL + Bing RSS engines — do not duplicate the engines).
# web_fetch: fetches a URL and returns clean text. Uses requests +
#   BeautifulSoup (same parsing logic as scrape_webpage in empire_tools.py)
#   with a Selenium fallback for JS-heavy pages.
import os
import time

import requests
from bs4 import BeautifulSoup
from crewai.tools import tool

from tools.internet_search_tool import internet_search  # noqa: F401

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
}


def _log(tool_name: str, detail: str) -> None:
    try:
        from empire_tools import log_agent_action
        log_agent_action(tool_name, detail)
    except Exception:
        pass


def _parse_html(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for junk in soup(["script", "style", "nav", "footer", "header"]):
        junk.extract()
    return soup.get_text(separator="
", strip=True)


@tool("Web Fetch")
def web_fetch(url: str, max_chars: int = 20000) -> str:
    """
    Fetch a URL and return clean readable text.
    Tries requests+BeautifulSoup first, falls back to Selenium for JS pages.
    """
    _log("Web Fetch", f"URL: {url}")
    text = None

    try:
        resp = requests.get(url, headers=_HEADERS, timeout=15)
        resp.raise_for_status()
        text = _parse_html(resp.text)
    except Exception as req_err:
        _log("Web Fetch", f"requests failed ({req_err}); trying Selenium")

    if not text:
        try:
            from selenium import webdriver
            from selenium.webdriver.chrome.options import Options
            from selenium.webdriver.chrome.service import Service
            opts = Options()
            opts.add_argument("--headless=new")
            opts.add_argument("--no-sandbox")
            opts.add_argument("--disable-dev-shm-usage")
            driver = webdriver.Chrome(service=Service("/usr/bin/chromedriver"), options=opts)
            driver.get(url)
            time.sleep(3)
            html = driver.page_source
            driver.quit()
            text = _parse_html(html)
        except Exception as sel_err:
            return f"❌ Web fetch failed for {url}: {sel_err}"

    if len(text) > max_chars:
        text = text[:max_chars] + "
... [truncated]"
    return text
