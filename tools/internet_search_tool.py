# tools/internet_search_tool.py
#
# Internet Search — keyless, package-free.
#
# Primary engine: MWMBL (https://api.mwmbl.org) — a small, open,
# keyless search index that returns clean title/url/snippet JSON and
# does not captcha-block datacenter IPs.
#
# Fallback engine: Bing RSS (https://www.bing.com/search?format=rss) —
# returns real RSS results for normal queries. No API key needed.
#
# Removed: Tavily keyless (returns HTTP 429 ip_rate_limit_exceeded from
# VPS/datacenter IPs — dead for us), Marginalia (returns junk homepage
# links for normal queries), DuckDuckGo Lite (IP-blocked).
#
# If every engine fails, the tool returns an explicit error message
# saying search failed — it never returns misleading fallback junk.
#
# Registry key (from the @tool display name "Internet Search"):
#     internet_search
#
# Parameter is `query`. The old name `raw_query` is remapped to
# `query` by agent_loop._TOOL_ARG_ALIASES for backward compat with
# old tool history — see orchestration/agent_loop.py.
import threading
import time
import urllib.parse

import requests
from bs4 import BeautifulSoup
from crewai.tools import tool


# Rate limiter — one search every 1.5 seconds, process-wide.
_search_lock      = threading.Lock()
_last_search_time = 0.0

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}


def _log(tool_name: str, detail: str) -> None:
    """Lazy log helper — avoids circular import with empire_tools."""
    try:
        from empire_tools import log_agent_action
        log_agent_action(tool_name, detail)
    except Exception:
        pass


def _flatten_mwmbl_title(title) -> str:
    """MWMBL returns title as a list of {value, is_bold} dicts."""
    if isinstance(title, list):
        return "".join(
            str(part.get("value", "")) if isinstance(part, dict) else str(part)
            for part in title
        ).strip()
    return str(title or "").strip()


def _flatten_mwmbl_extract(extract) -> str:
    """MWMBL returns extract as a list of {value, is_bold} dicts."""
    if isinstance(extract, list):
        return " ".join(
            str(part.get("value", "")) if isinstance(part, dict) else str(part)
            for part in extract
        ).strip()
    return str(extract or "").strip()


# ── Engine 1: MWMBL (keyless, datacenter-friendly) ───────────────────
def _mwmbl(query: str) -> list:
    """
    Call the MWMBL search API. Returns clean JSON results with
    title / url / extract. Works from cloud/VPS IPs.
    """
    r = requests.get(
        "https://api.mwmbl.org/api/v1/search/",
        headers=_HEADERS,
        params={"s": query},
        timeout=15,
    )
    r.raise_for_status()
    data = r.json()

    out = []
    for it in (data or [])[:8]:
        title = _flatten_mwmbl_title(it.get("title"))
        url = (it.get("url") or "").strip()
        snippet = _flatten_mwmbl_extract(it.get("extract"))
        if title and url:
            out.append({"Title": title, "Link": url, "Snippet": snippet})
        if len(out) >= 5:
            break
    return out


# ── Engine 2: Bing RSS (keyless, real results) ───────────────────────
def _bing_rss(query: str) -> list:
    """
    Query Bing's RSS search feed. Returns real results as XML.
    No API key required.
    """
    r = requests.get(
        "https://www.bing.com/search",
        headers=_HEADERS,
        params={"q": query, "format": "rss"},
        timeout=15,
    )
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "xml")
    out = []
    for item in soup.find_all("item"):
        title = (item.find("title").get_text(strip=True)
                 if item.find("title") else "")
        link = (item.find("link").get_text(strip=True)
                if item.find("link") else "")
        desc = (item.find("description").get_text(" ", strip=True)
                if item.find("description") else "")
        if title and link:
            out.append({"Title": title, "Link": link, "Snippet": desc})
        if len(out) >= 5:
            break
    return out


# ── Engine chain ─────────────────────────────────────────────────────
# MWMBL first (best relevance + snippets in testing), Bing RSS as
# fallback. No Marginalia / DDG / Mojeek — those return junk or block
# datacenter IPs.
_ENGINES = [
    ("mwmbl",    _mwmbl),
    ("bing-rss", _bing_rss),
]


@tool("Internet Search")
def internet_search(query: str):
    """
    Searches the live internet and returns the top 5 results as
    title / URL / snippet. No API key or account required.

    Use this for any question that needs current information from the
    web — news, sports, prices, releases, docs, anything that isn't
    in a local file and isn't in your training data.

    If the top results don't answer the question, rephrase the query
    and try again with a narrower or different phrasing. Do NOT
    repeat the identical query — it will return the same results.

    If you already know the exact URL of a page, use `scrape_webpage`
    instead — it returns the full page, not just snippets.

    Args:
      query: Plain-English search query. Can be anything — general
             knowledge, sports scores, news, technical docs.
             Examples:
               "Erling Haaland goal September 2026"
               "FastAPI background tasks"
               "current price of bitcoin"

    EXAMPLES:
      internet_search(query="Haaland Manchester City result yesterday")
      internet_search(query="FastAPI background tasks tutorial")
      internet_search(query="FastAPI vs Flask 2026")
    """
    global _last_search_time
    with _search_lock:
        elapsed = time.time() - _last_search_time
        if elapsed < 1.5:
            time.sleep(1.5 - elapsed)
        _last_search_time = time.time()

    _log("Internet Search", query)

    errors = []
    for name, fn in _ENGINES:
        try:
            results = fn(query)
        except requests.exceptions.RequestException as e:
            errors.append(f"{name}: {type(e).__name__}")
            continue
        except Exception as e:
            errors.append(f"{name}: {type(e).__name__}")
            continue

        if results:
            _log("Internet Search",
                 f"served by {name} ({len(results)} results)")
            output = f"✅ SEARCH RESULTS for: '{query}'\n\n"
            for i, res in enumerate(results, 1):
                snippet = res.get("Snippet", "")
                if len(snippet) > 400:
                    snippet = snippet[:397] + "..."
                output += (
                    f"{i}. **{res['Title']}**\n"
                    f"🔗 {res['Link']}\n"
                    f"📄 {snippet}\n\n"
                )
            return output

        errors.append(f"{name}: no results")

    return (
        "❌ SEARCH FAILED: all search engines failed or returned no results.\n"
        f"Tried: {', '.join(errors)}.\n"
        "This is a tool failure, not a 'no results' outcome. "
        "Tell the user the search service is unavailable; do not guess."
    )
