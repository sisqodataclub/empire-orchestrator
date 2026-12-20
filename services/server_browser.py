"""Server-side browser session manager for in-dashboard login.

Primary backend: Steel (steel-browser) — a remote/containerized Chromium
service reached over HTTP at STEEL_BASE_URL. Fallback backend: local
Playwright headless Chromium, used automatically when STEEL_BASE_URL is
unset or the Steel service is unreachable.

A user starts a session for a site URL + account label, completes the login
(by submitting credentials/2FA through the dashboard, or by interacting with
the live screenshot), and when they click Finish the browser's cookies are
returned so the dashboard can upsert them into session_cookies.
"""
import base64
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid


STEEL_BASE_URL = os.environ.get("STEEL_BASE_URL", "").rstrip("/")
STEEL_TIMEOUT = float(os.environ.get("STEEL_TIMEOUT", "60"))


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


class BrowserSession:
    def __init__(self, session_id, site_url, account_label):
        self.id = session_id
        self.site_url = site_url
        self.account_label = account_label
        self.created_at = time.time()
        self.status = "starting"
        self.error = None
        self.backend = None  # "steel" or "playwright"
        self.steel_session_id = None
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
        """Create a Steel session and navigate to the target URL."""
        status, body = _steel_request("POST", "/v1/sessions", {
            "url": self.site_url,
            "dimensions": {"width": 1280, "height": 900},
        })
        if status not in (200, 201) or not isinstance(body, dict):
            return False, body.get("error", f"Steel session create failed ({status})")
        sid = body.get("id") or body.get("sessionId") or body.get("session_id")
        if not sid:
            return False, "Steel did not return a session id"
        self.steel_session_id = sid
        self.backend = "steel"
        # Give the page a moment to settle.
        try:
            _steel_request("POST", f"/v1/sessions/{sid}/actions", {
                "action": "waitForLoadState", "state": "networkidle", "timeout": 30000,
            }, timeout=40)
        except Exception:
            pass
        return True, None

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
        try:
            self.page.wait_for_selector(
                "input[type=email], input[type=password], input[name=email], input[name=password], input[type=text]",
                timeout=15000,
            )
        except Exception:
            pass
        self.backend = "playwright"

    def start(self):
        try:
            if STEEL_BASE_URL:
                ok, err = self._start_steel()
                if not ok:
                    self.error = f"Steel unavailable ({err}); falling back to Playwright"
                    self._start_playwright()
            else:
                self._start_playwright()
            self.status = "ready"
        except Exception as exc:
            self.status = "error"
            self.error = str(exc)

    # ------------------------------------------------------------------
    # Cookie persistence
    # ------------------------------------------------------------------
    def get_cookies(self):
        if self.backend == "steel" and self.steel_session_id:
            status, body = _steel_request("GET", f"/v1/sessions/{self.steel_session_id}/cookies")
            if status == 200:
                if isinstance(body, list):
                    return body
                if isinstance(body, dict):
                    return body.get("cookies", []) or []
            return []
        if self.page:
            try:
                return self.context.cookies() if self.context else []
            except Exception:
                return []
        return []

    def persist_cookies(self):
        """Persist current browser cookies into the SQLite store."""
        cookies = self.get_cookies()
        try:
            conn = _db_conn()
            with conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS session_cookies ("
                    "session_id TEXT, name TEXT, value TEXT, domain TEXT, path TEXT, "
                    "httpOnly INTEGER, secure INTEGER, sameSite TEXT, expirationDate REAL, "
                    "PRIMARY KEY(session_id, name, domain, path))"
                )
                for c in cookies:
                    conn.execute(
                        "INSERT INTO session_cookies (session_id, name, value, domain, path, httpOnly, secure, sameSite, expirationDate) "
                        "VALUES (?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(session_id, name, domain, path) DO UPDATE SET value=excluded.value, "
                        "httpOnly=excluded.httpOnly, secure=excluded.secure, sameSite=excluded.sameSite, expirationDate=excluded.expirationDate",
                        (self.id, c.get("name"), c.get("value"), c.get("domain"), c.get("path"),
                         int(c.get("httpOnly", False)), int(c.get("secure", False)),
                         c.get("sameSite"), c.get("expirationDate")),
                    )
            conn.close()
        except Exception:
            pass
        return cookies

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def login(self, email, password, email_selector=None, password_selector=None, submit_selector=None):
        """Explicit login step: fill credentials, submit, wait, save cookies."""
        em_sel = email_selector or "input[type=email], input[name=email], input[type=text]"
        pw_sel = password_selector or "input[type=password], input[name=password]"
        with self._lock:
            if self.backend == "steel" and self.steel_session_id:
                try:
                    sid = self.steel_session_id
                    _steel_request("POST", f"/v1/sessions/{sid}/actions", {"action": "waitForSelector", "selector": em_sel, "timeout": 15000})
                    _steel_request("POST", f"/v1/sessions/{sid}/actions", {"action": "fill", "selector": em_sel, "value": email or ""})
                    _steel_request("POST", f"/v1/sessions/{sid}/actions", {"action": "fill", "selector": pw_sel, "value": password or ""})
                    if submit_selector:
                        _steel_request("POST", f"/v1/sessions/{sid}/actions", {"action": "click", "selector": submit_selector})
                    else:
                        _steel_request("POST", f"/v1/sessions/{sid}/actions", {"action": "press", "selector": pw_sel, "key": "Enter"})
                    _steel_request("POST", f"/v1/sessions/{sid}/actions", {"action": "waitForLoadState", "state": "networkidle", "timeout": 30000}, timeout=40)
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
            if self.backend == "steel" and self.steel_session_id:
                status, body = _steel_request("GET", f"/v1/sessions/{self.steel_session_id}/screenshot")
                if status == 200 and isinstance(body, dict):
                    b64 = body.get("base64") or body.get("data") or body.get("image")
                    if b64:
                        return "data:image/png;base64," + b64, None
                    if body.get("url"):
                        return body["url"], None
                return None, body.get("error", "Steel screenshot failed")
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
            if self.backend == "steel" and self.steel_session_id:
                status, body = _steel_request("GET", f"/v1/sessions/{self.steel_session_id}")
                if status == 200 and isinstance(body, dict):
                    return body.get("url") or body.get("currentUrl")
                return None
            return self.page.url if self.page else None
        except Exception:
            return None

    def interact(self, action, selector=None, text=None, x=None, y=None, url=None):
        with self._lock:
            if self.backend == "steel" and self.steel_session_id:
                sid = self.steel_session_id
                payload = {"action": action}
                if action == "goto" and url:
                    payload = {"action": "goto", "url": url}
                elif action == "click" and selector:
                    payload = {"action": "click", "selector": selector}
                elif action == "fill" and selector is not None:
                    payload = {"action": "fill", "selector": selector, "value": text or ""}
                elif action == "type" and selector is not None:
                    payload = {"action": "type", "selector": selector, "text": text or ""}
                elif action == "press" and selector is not None:
                    payload = {"action": "press", "selector": selector, "key": text or "Enter"}
                elif action == "click_xy" and x is not None and y is not None:
                    payload = {"action": "click", "x": float(x), "y": float(y)}
                elif action == "wait":
                    payload = {"action": "waitForTimeout", "timeout": int(text or 1000)}
                elif action == "back":
                    payload = {"action": "goBack"}
                else:
                    return {"ok": False, "error": "Unknown action"}
                status, body = _steel_request("POST", f"/v1/sessions/{sid}/actions", payload)
                if status in (200, 201):
                    return {"ok": True, "url": self.current_url()}
                return {"ok": False, "error": body.get("error", f"Steel action failed ({status})")}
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
            if self.backend == "steel" and self.steel_session_id:
                _steel_request("DELETE", f"/v1/sessions/{self.steel_session_id}")
                self.steel_session_id = None
            if self.context:
                self.context.close()
            if self.playwright:
                self.playwright.stop()
        except Exception:
            pass
        self.status = "closed"


# ----------------------------------------------------------------------
# Session registry (module-level, mirrors the original Playwright version)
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


def create_session(site_url, account_label):
    sid = uuid.uuid4().hex[:12]
    sess = BrowserSession(sid, site_url, account_label)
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
