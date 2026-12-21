from crewai.tools import tool
import requests
from bs4 import BeautifulSoup
from tools.internet_search_tool import internet_search

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
}


def _parse_html(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for junk in soup(["script", "style", "nav", "footer", "header"]):
        junk.extract()
    return soup.get_text(separator="\n", strip=True)


@tool("Web Search")
def web_search(query: str, max_results: int = 5) -> str:
    """Search the web using MWMBL + Bing RSS and return titles, links and snippets."""
    return internet_search(query, max_results=max_results)


@tool("Web Fetch")
def fetch_page(url: str, max_chars: int = 20000) -> str:
    """Fetch a URL and return clean readable text."""
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=15)
        resp.raise_for_status()
        text = _parse_html(resp.text)
    except Exception as e:
        return f"Web fetch failed for {url}: {e}"
    if len(text) > max_chars:
        text = text[:max_chars] + "... [truncated]"
    return text
