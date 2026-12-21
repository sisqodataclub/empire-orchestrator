"""Server-side browser session manager for in-dashboard login.

Primary backend: Steel (steel-browser) — a remote/containerized Chromium
service reached over HTTP at STEEL_BASE_URL. Steel exposes a session
creation REST API (POST /v1/sessions) that returns a websocketUrl, which is
a Chrome DevTools Protocol (CDP) root endpoint. Navigation, screenshots,
input and cookie access are all performed over that CDP websocket; Steel
does NOT expose REST /screenshot or /actions routes and does not navigate
from a 'url' field on session create.

Fallback backend: local Playwright headless Chromium, used only when
STEEL_BASE_URL is unset or the Steel service is unreachable.

Failures to navigate or capture a screenshot are propagated: the session
does not report 'ready' when the page could not actually be loaded.
"""
import base64
import json
import logging
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid


logger = logging.getLogger(__name__)
STEEL_BASE_URL = os.environ.get("STEEL_BASE_URL", "").rstrip("/")
STEEL_PUBLIC_URL = os.environ.get("STEEL_PUBLIC_URL", "http://153.92.208.112:3000").rstrip("/")
STEEL_TIMEOUT = float(os.environ.get("STEEL_TIMEOUT", "60"))
STEEL_SESSION_TIMEOUT_MS = int(os.environ.get("STEEL_SESSION_TIMEOUT_MS", "900000"))


def _db_conn():
    path = os.environ.get("TELEGRAM_DB_PATH", "/app/data/workspaces/telegram_bots.db")
    return sqlite3.connect(path, timeout=30)


def _steel_request(method, path, payload=None, timeout=None):
    """Minimal JSON HTTP client for the Steel service. Returns (status, body)."""
    url = STEEL_BASE_URL + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout or STEEL_TIMEOUT) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                return resp.status, {"raw": raw.decode("utf-8", "replace")}
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8") or "{}")
        except Exception:
            body = {"error": str(exc)}
        return exc.code, body
    except Exception as exc:
        return 0, {"error": str(exc)}


class _CDPError(Exception):
    pass


class SteelCDP:
    """Thin synchronous Chrome DevTools Protocol client over a Steel websocket.

    Steel's websocketUrl is a browser-level CDP endpoint. We attach to the
    first real page target (flattened session) and issue Page/Runtime/Input/
    Network commands on that session.
    """

    def __init__(self, ws_url, timeout=None):
        self.ws_url = ws_url
        self.timeout = timeout or STEEL_TIMEOUT
        self.ws = None
        self.session_id = None
        self._next_id = 0
        self._lock = threading.Lock()
        self._bad_responses = {}

    def connect(self):
        import websocket  # websocket-client
        self.ws = websocket.create_connection(self.ws_url, timeout=self.timeout)
        # Find a page target and attach to it (flattened session).
        targets = self._send("Target.getTargets", {})
        page = None
        for t in targets.get("targetInfos", []):
            if t.get("type") == "page":
                page = t
                break
        if not page:
            # No page yet — create one.
            created = self._send("Target.createTarget", {"url": "about:blank"})
            page = {"targetId": created.get("targetId")}
        attached = self._send("Target.attachToTarget", {
            "targetId": page["targetId"], "flatten": True,
        })
        self.session_id = attached.get("sessionId")
        if not self.session_id:
            raise _CDPError("Failed to attach to a page target")
        self._send("Page.enable", {})
        self._send("Runtime.enable", {})
        self._send("Network.enable", {})
        return self

    def _send(self, method, params=None, timeout=None):
        """Send a CDP command and return its result (raises _CDPError on failure)."""
        if self.ws is None:
            raise _CDPError("CDP websocket is not connected")
        with self._lock:
            self._next_id += 1
            msg_id = self._next_id
            payload = {"id": msg_id, "method": method, "params": params or {}}
            if self.session_id and method not in ("Target.getTargets", "Target.attachToTarget", "Target.createTarget"):
                payload["sessionId"] = self.session_id
            self.ws.settimeout(timeout or self.timeout)
            self.ws.send(json.dumps(payload))
            deadline = time.time() + (timeout or self.timeout)
            while time.time() < deadline:
                raw = self.ws.recv()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if msg.get("id") != msg_id:
                    self._record_net_event(msg)
                    continue  # event or unrelated reply
                if "error" in msg:
                    err = msg["error"]
                    raise _CDPError(err.get("message") if isinstance(err, dict) else str(err))
                return msg.get("result", {})
            raise _CDPError(f"CDP command {method} timed out")

    _SAFE_HDRS = ("server", "content-type", "cf-ray")
    _SAFE_HDR_PREFIXES = ("x-akamai-", "x-edge-")
    _LOG_CT = ("text/html", "application/json", "text/plain")

    def _record_net_event(self, msg):
        """Record requestId/status/content-type for 4xx/5xx document or XHR responses."""
        try:
            if msg.get("method") != "Network.responseReceived":
                return
            params = msg.get("params") or {}
            resp = params.get("response") or {}
            status = int(resp.get("status") or 0)
            if status < 400:
                return
            rtype = params.get("type") or ""
            if rtype not in ("Document", "XHR", "Fetch"):
                return
            rid = params.get("requestId")
            if not rid:
                return
            headers = {k.lower(): v for k, v in (resp.get("headers") or {}).items()}
            ct = (headers.get("content-type") or "").split(";")[0].strip().lower()
            self._bad_responses[rid] = {
                "status": status,
                "ct": ct,
                "url": resp.get("url") or "",
                "headers": headers,
            }
        except Exception:
            pass

    def _log_bad_response(self, url_hint=None):
        """Fetch + log body/headers for recorded 4xx/5xx responses. Safe, best-effort."""
        for rid, info in list(self._bad_responses.items()):
            try:
                status = info.get("status")
                ct = info.get("ct") or ""
                headers = info.get("headers") or {}
                safe = {}
                for k, v in headers.items():
                    if k in self._SAFE_HDRS or any(k.startswith(p) for p in self._SAFE_HDR_PREFIXES):
                        safe[k] = v
                body_txt = ""
                if any(ct.startswith(p) for p in self._LOG_CT):
                    try:
                        res = self._send("Network.getResponseBody", {"requestId": rid}, timeout=10)
                        body = res.get("body") or ""
                        if res.get("base64Encoded"):
                            try:
                                import base64 as _b64
                                body = _b64.b64decode(body).decode("utf-8", "replace")
                            except Exception:
                                body = "<binary>"
                        body_txt = body[:800]
                    except Exception as exc:
                        body_txt = f"<body-unavailable: {exc}>"
                host = ""
                try:
                    from urllib.parse import urlparse
                    host = urlparse(info.get("url") or (url_hint or "")).hostname or ""
                except Exception:
                    pass
                hdr_str = " ".join(f"{k}={v}" for k, v in safe.items())
                logger.warning(
                    "[%s %s] status=%s ct=%s %s body[:800]=%s",
                    host or "unknown", status, status, ct, hdr_str, body_txt,
                )
            except Exception:
                pass
        self._bad_responses.clear()

    # -- high level helpers ------------------------------------------------
    def navigate(self, url, timeout=None):
        res = self._send("Page.navigate", {"url": url}, timeout=timeout)
        if res.get("errorText"):
            raise _CDPError(f"Navigation to {url} failed: {res['errorText']}")
        # Best-effort wait for load event.
        self._wait_loaded(timeout or 30000)
        self._log_bad_response(url_hint=url)
        return res

    def _wait_loaded(self, timeout_ms):
        try:
            self._send("Runtime.evaluate", {
                "expression": "document.readyState",
                "returnByValue": True,
            }, timeout=max(5, timeout_ms / 1000.0))
        except Exception:
            pass

    def evaluate(self, expression, timeout=None):
        res = self._send("Runtime.evaluate", {
            "expression": expression, "returnByValue": True,
        }, timeout=timeout)
        if res.get("exceptionDetails"):
            raise _CDPError(str(res["exceptionDetails"]))
        return res.get("result", {}).get("value")

    def current_url(self):
        try:
            return self.evaluate("window.location.href")
        except Exception:
            return None

    def screenshot(self):
        res = self._send("Page.captureScreenshot", {"format": "png"})
        data = res.get("data")
        if not data:
            raise _CDPError("Steel returned an empty screenshot")
        return data

    def cookies(self):
        res = self._send("Network.getAllCookies", {})
        return res.get("cookies", []) or []

    def call_function_on_selector(self, selector, func_body, args=None, timeout=None):
        """Run a JS function against the first element matching selector."""
        js = (
            "(function(){var el=document.querySelector(%s);"
            "if(!el){return {__missing:true};}"
            "var fn=%s; return fn(el, %s);})()"
            % (json.dumps(selector), func_body, json.dumps(args or []))
        )
        return self.evaluate(js, timeout=timeout)

    def close(self):
        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:
            pass
        self.ws = None
        self.session_id = None


class BrowserSession:
    def __init__(self, session_id, site_url, account_label, org_id=None):
        self.id = session_id
        self.site_url = site_url
        self.account_label = account_label
        self.org_id = org_id
        self.created_at = time.time()
        self.status = "starting"
        self.error = None
        self.backend = None  # "steel" or "playwright"
        self.steel_session_id = None
        self.debug_url = None
        self.session_viewer_url = None
        self.cdp = None
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None
        self.user_data_dir = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # Backend selection
    # ------------------------------------------------------------------
    def _start_steel(self):
        """Create a Steel session, connect over CDP, and navigate."""
        status, body = _steel_request("POST", "/v1/sessions", {
            "dimensions": {"width": 1280, "height": 900},
            # interactive live view: never disable the interactive debug config
            "debugConfig": {"interactive": True},
            "timeout": STEEL_SESSION_TIMEOUT_MS,
        })
        if status not in (200, 201) or not isinstance(body, dict):
            return False, body.get("error", f"Steel session create failed ({status})")
        sid = body.get("id") or body.get("sessionId") or body.get("session_id")
        if not sid:
            return False, "Steel did not return a session id"
        # Live interactive viewer URLs: point the iframe at the API proxy route
        # (/api/v1/dashboard/browser/viewer), which fetches Steel's debug page and
        # rewrites its hardcoded ws://localhost:3000 cast URL to the public Steel host.
        self.debug_url = self._public_viewer_url()
        self.session_viewer_url = self.debug_url
        ws_url = body.get("websocketUrl") or body.get("wsUrl")
        if not ws_url:
            return False, "Steel did not return a websocketUrl"
        # The websocketUrl may be advertised as localhost; rewrite to the
        # Steel host we actually reached over HTTP.
        ws_url = self._rewrite_ws_url(ws_url)
        self.steel_session_id = sid
        try:
            self.cdp = SteelCDP(ws_url, timeout=STEEL_TIMEOUT).connect()
            if self.site_url:
                self.cdp.navigate(self.site_url)
        except Exception as exc:
            self.cdp = None
            return False, str(exc)
        self.backend = "steel"
        return True, None

    def _public_viewer_url(self):
        """API proxy route that serves Steel's debug viewer HTML with the cast WS rewritten."""
        try:
            from urllib.parse import urlparse
            public = urlparse(STEEL_PUBLIC_URL)
            host = public.hostname or "153.92.208.112"
            return f"http://{host}:8001/api/v1/dashboard/browser/viewer"
        except Exception:
            return "http://153.92.208.112:8001/api/v1/dashboard/browser/viewer"

    def _rewrite_ws_url(self, ws_url):
        """Point an advertised localhost websocket URL at the real Steel host."""
        return self._rewrite_host(ws_url)

    def _rewrite_viewer_url(self, viewer_url):
        """Point an advertised localhost viewer/debug URL at the browser-reachable Steel host."""
        if not viewer_url:
            return viewer_url
        try:
            from urllib.parse import urlparse, urlunparse
            parsed = urlparse(viewer_url)
            public = urlparse(STEEL_PUBLIC_URL)
            host = public.hostname or parsed.hostname
            port = public.port or parsed.port
            netloc = f"{host}:{port}" if port else host
            return urlunparse((parsed.scheme or public.scheme or "http", netloc, parsed.path or "/", "", parsed.query, parsed.fragment))
        except Exception:
            return self._rewrite_host(viewer_url)

    def _rewrite_host(self, url):
        """Rewrite localhost/127.0.0.1 advertised URLs to the real STEEL_BASE_URL host."""
        if not url:
            return url
        try:
            from urllib.parse import urlparse, urlunparse
            parsed = urlparse(url)
            base = urlparse(STEEL_BASE_URL)
            if parsed.hostname not in ("localhost", "127.0.0.1", "0.0.0.0") and not STEEL_BASE_URL:
                return url
            host = base.hostname or parsed.hostname
            port = base.port or parsed.port
            netloc = f"{host}:{port}" if port else host
            return urlunparse((parsed.scheme, netloc, parsed.path or "/", "", parsed.query, parsed.fragment))
        except Exception:
            return url

    def _start_playwright(self):
        """Fallback: local headless Chromium via Playwright."""
        from playwright.sync_api import sync_playwright
        self.playwright = sync_playwright().start()
        profile_dir = os.environ.get("BROWSER_PROFILE_DIR", "/app/data/workspaces/browser_profiles")
        os.makedirs(profile_dir, exist_ok=True)
        self.user_data_dir = os.path.join(profile_dir, self.id)
        self.context = self.playwright.chromium.launch_persistent_context(
            self.user_data_dir,
            headless=True,
            viewport={"width": 1280, "height": 900},
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.page.goto(self.site_url, wait_until="domcontentloaded", timeout=60000)
        try:
            self.page.wait_for_load_state("networkidle", timeout=30000)
        except Exception:
            pass
        self.backend = "playwright"

    def live_view(self):
        """Return the Steel interactive live-view URLs (None for non-Steel backends)."""
        return {
            "debug_url": self.debug_url,
            "session_viewer_url": self.session_viewer_url,
            "interactive": bool(self.debug_url or self.session_viewer_url),
        }

    def start(self):
        try:
            if STEEL_BASE_URL:
                ok, err = self._start_steel()
                if not ok:
                    self.error = f"Steel unavailable ({err}); falling back to Playwright"
                    self._start_playwright()
            else:
                self._start_playwright()
            # Confirm the browser is actually usable before reporting ready.
            if self.backend == "steel":
                if not self.cdp or not self.cdp.current_url():
                    raise RuntimeError("Steel session did not load a page")
            self.status = "ready"
        except Exception as exc:
            self.status = "error"
            self.error = str(exc)

    # ------------------------------------------------------------------
    # Cookie persistence
    # ------------------------------------------------------------------
    def get_cookies(self):
        if self.backend == "steel" and self.cdp:
            try:
                return self.cdp.cookies()
            except Exception:
                return []
        if self.page:
            try:
                return self.context.cookies() if self.context else []
            except Exception:
                return []
        return []

    def persist_cookies(self):
        """Upsert current browser cookies into the org's SessionCookie store.

        Uses the same shared helper as POST /api/v1/dashboard/browser/finish
        (app.services.cookie_store.upsert_session_cookies) so the dashboard,
        browser_diagnostics and the explicit Finish path all read/write the
        same session_cookies table (org_id/domain/name/path).
        """
        cookies = self.get_cookies()
        if not self.org_id:
            logger.warning("persist_cookies skipped: session %s has no org_id", self.id)
            return cookies
        try:
            from app.services.cookie_store import upsert_session_cookies
            upsert_session_cookies(self.org_id, cookies, self.account_label)
        except Exception:
            logger.exception("persist_cookies failed for session %s", self.id)
        return cookies

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def _steel_fill(self, selector, value):
        js = (
            "(function(){var el=document.querySelector(%s);"
            "if(!el){return 'missing';}"
            "el.focus();el.value=%s;"
            "el.dispatchEvent(new Event('input',{bubbles:true}));"
            "el.dispatchEvent(new Event('change',{bubbles:true}));"
            "return 'ok';})()"
            % (json.dumps(selector), json.dumps(value or ""))
        )
        return self.cdp.evaluate(js)

    def _steel_focus(self, selector):
        js = (
            "(function(){var el=document.querySelector(%s);"
            "if(!el){return 'missing';}"
            "el.focus();"
            "try{el.select&&el.select();}catch(e){}"
            "return 'ok';})()" % json.dumps(selector)
        )
        return self.cdp.evaluate(js)

    def _steel_insert_text(self, text):
        """Insert text into the currently focused element via real CDP input."""
        self.cdp._send("Input.insertText", {"text": text or ""})
        return "ok"

    def _steel_dispatch_key(self, key, code=None, key_code=None):
        """Send a real key press (keydown+keyup) through CDP Input."""
        code = code or key
        kc = key_code if key_code is not None else (13 if key == "Enter" else 0)
        params = {"type": "keyDown", "key": key, "code": code, "windowsVirtualKeyCode": kc, "nativeVirtualKeyCode": kc}
        self.cdp._send("Input.dispatchKeyEvent", params)
        params2 = dict(params); params2["type"] = "keyUp"
        self.cdp._send("Input.dispatchKeyEvent", params2)
        return "ok"

    def _steel_click_xy(self, x, y):
        """Real mouse click at viewport coordinates so the element receives focus."""
        x = float(x); y = float(y)
        self.cdp._send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        self.cdp._send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1})
        self.cdp._send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})
        return "ok"

    def _steel_click(self, selector):
        js = (
            "(function(){var el=document.querySelector(%s);"
            "if(!el){return 'missing';}"
            "el.click();return 'ok';})()" % json.dumps(selector)
        )
        return self.cdp.evaluate(js)

    def _steel_press_enter(self, selector):
        js = (
            "(function(){var el=document.querySelector(%s);"
            "if(!el){return 'missing';}"
            "el.focus();"
            "['keydown','keypress','keyup'].forEach(function(t){"
            "  el.dispatchEvent(new KeyboardEvent(t,{key:'Enter',code:'Enter',keyCode:13,which:13,bubbles:true}));"
            "});"
            "if(el.form && el.form.requestSubmit){el.form.requestSubmit();}"
            "return 'ok';})()" % json.dumps(selector)
        )
        return self.cdp.evaluate(js)

    def login(self, email, password, email_selector=None, password_selector=None, submit_selector=None):
        """Explicit login step: fill credentials, submit, wait, save cookies."""
        em_sel = email_selector or "input[type=email], input[name=email], input[type=text]"
        pw_sel = password_selector or "input[type=password], input[name=password]"
        with self._lock:
            if self.backend == "steel" and self.cdp:
                try:
                    self._steel_fill(em_sel, email or "")
                    self._steel_fill(pw_sel, password or "")
                    if submit_selector:
                        self._steel_click(submit_selector)
                    else:
                        self._steel_press_enter(pw_sel)
                    time.sleep(1.5)
                except Exception as exc:
                    return {"ok": False, "error": str(exc)}
                self.persist_cookies()
                return {"ok": True, "url": self.current_url()}
            if not self.page:
                return {"ok": False, "error": "Browser not ready"}
            try:
                self.page.wait_for_selector(em_sel, timeout=15000)
                self.page.fill(em_sel, email or "", timeout=15000)
                self.page.fill(pw_sel, password or "", timeout=15000)
                if submit_selector:
                    self.page.click(submit_selector, timeout=15000)
                else:
                    self.page.press(pw_sel, "Enter", timeout=15000)
                try:
                    self.page.wait_for_load_state("networkidle", timeout=30000)
                except Exception:
                    pass
                self.page.wait_for_timeout(1000)
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        self.persist_cookies()
        return {"ok": True, "url": self.current_url()}

    def screenshot(self):
        with self._lock:
            if self.status == "error":
                return None, self.error
            if self.backend == "steel":
                if not self.cdp:
                    return None, "Steel session not connected"
                try:
                    b64 = self.cdp.screenshot()
                    return "data:image/png;base64," + b64, None
                except Exception as exc:
                    return None, str(exc)
            if not self.page:
                return None, "Browser not ready"
            try:
                png = self.page.screenshot(type="png", full_page=False)
                if not png:
                    return None, "Empty screenshot"
                return "data:image/png;base64," + base64.b64encode(png).decode("ascii"), None
            except Exception as exc:
                return None, str(exc)

    def current_url(self):
        try:
            if self.backend == "steel":
                return self.cdp.current_url() if self.cdp else None
            return self.page.url if self.page else None
        except Exception:
            return None

    def interact(self, action, selector=None, text=None, x=None, y=None, url=None):
        with self._lock:
            if self.backend == "steel" and self.cdp:
                try:
                    if action == "goto" and url:
                        self.cdp.navigate(url)
                    elif action == "click" and selector:
                        res = self._steel_click(selector)
                        if res == "missing":
                            return {"ok": False, "error": f"Selector not found: {selector}"}
                    elif action in ("fill", "type") and selector is not None:
                        res = self._steel_fill(selector, text or "")
                        if res == "missing":
                            return {"ok": False, "error": f"Selector not found: {selector}"}
                    elif action == "type_text":
                        # Type into whatever element currently has focus (after click_xy).
                        self._steel_insert_text(text or "")
                    elif action == "key":
                        self._steel_dispatch_key(text or "Enter")
                    elif action == "press" and selector is not None:
                        if (text or "Enter") == "Enter":
                            self._steel_press_enter(selector)
                        else:
                            self._steel_fill(selector, text)
                    elif action == "click_xy" and x is not None and y is not None:
                        self._steel_click_xy(x, y)
                    elif action == "wait":
                        time.sleep(int(text or 1000) / 1000.0)
                    elif action == "back":
                        self.cdp.evaluate("history.back()")
                    else:
                        return {"ok": False, "error": "Unknown action"}
                    return {"ok": True, "url": self.current_url()}
                except Exception as exc:
                    return {"ok": False, "error": str(exc)}
            if not self.page:
                return {"ok": False, "error": "Browser not ready"}
            try:
                if action == "goto" and url:
                    self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
                elif action == "click" and selector:
                    self.page.click(selector, timeout=15000)
                elif action == "fill" and selector is not None:
                    self.page.fill(selector, text or "", timeout=15000)
                elif action == "type" and selector is not None:
                    self.page.type(selector, text or "", timeout=15000)
                elif action == "press" and selector is not None:
                    self.page.press(selector, text or "Enter", timeout=15000)
                elif action == "click_xy" and x is not None and y is not None:
                    self.page.mouse.click(float(x), float(y))
                elif action == "wait":
                    self.page.wait_for_timeout(int(text or 1000))
                elif action == "back":
                    self.page.go_back()
                else:
                    return {"ok": False, "error": "Unknown action"}
                return {"ok": True, "url": self.current_url()}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

    def close(self):
        try:
            # Save cookies/context before tearing the session down.
            if self.status not in ("closed",) and (self.backend == "steel" and self.cdp):
                try:
                    self.persist_cookies()
                except Exception:
                    pass
            if self.backend == "steel" and self.steel_session_id:
                if self.cdp:
                    self.cdp.close()
                    self.cdp = None
                sid = self.steel_session_id
                status, body = _steel_request("DELETE", f"/v1/sessions/{sid}")
                if status == 404:
                    logger.info("Steel session %s already closed (404); dropping local id", sid)
                elif status not in (200, 201, 204):
                    logger.warning("Steel session %s delete returned %s: %s", sid, status, body)
                self.steel_session_id = None
            if self.context:
                self.context.close()
            if self.playwright:
                self.playwright.stop()
        except Exception:
            pass
        self.status = "closed"


# ----------------------------------------------------------------------
# Session registry
# ----------------------------------------------------------------------
_SESSIONS = {}
_SESSIONS_LOCK = threading.Lock()


def cleanup_old_sessions(max_age=1800):
    """Close sessions older than max_age seconds and prune DB rows."""
    now = time.time()
    with _SESSIONS_LOCK:
        stale = [sid for sid, sess in _SESSIONS.items() if now - sess.created_at > max_age]
    for sid in stale:
        close_session(sid)
    try:
        conn = _db_conn()
        with conn:
            conn.execute("DELETE FROM browser_sessions WHERE created_at < ?", (now - max_age,))
        conn.close()
    except Exception:
        pass


def create_session(site_url, account_label, org_id=None):
    sid = uuid.uuid4().hex[:12]
    sess = BrowserSession(sid, site_url, account_label, org_id=org_id)
    with _SESSIONS_LOCK:
        _SESSIONS[sid] = sess
    threading.Thread(target=sess.start, daemon=True).start()
    return sess


def get_session(sid):
    with _SESSIONS_LOCK:
        return _SESSIONS.get(sid)


def list_sessions():
    with _SESSIONS_LOCK:
        return list(_SESSIONS.values())


def close_session(sid):
    with _SESSIONS_LOCK:
        sess = _SESSIONS.pop(sid, None)
    if sess:
        sess.close()
        return True
    return False
