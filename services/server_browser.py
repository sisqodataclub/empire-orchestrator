"""Server-side browser session manager for in-dashboard login.

Runs a real headless Chromium (Playwright) inside the dashboard container.
A user starts a session for a site URL + account label, completes the login
(by submitting credentials/2FA through the dashboard, or by interacting with
the live screenshot), and when they click Finish the browser's cookies are
returned so the dashboard can upsert them into session_cookies.
"""
import asyncio
import base64
import os
import sqlite3
import threading
import time
import uuid


class BrowserSession:
    def __init__(self, session_id, site_url, account_label):
        self.id = session_id
        self.site_url = site_url
        self.account_label = account_label
        self.created_at = time.time()
        self.status = "starting"
        self.error = None
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None
        self._lock = threading.Lock()

    def start(self):
        try:
            from playwright.sync_api import sync_playwright
            self.playwright = sync_playwright().start()
            # Headed Chromium with a persistent profile so cookies survive restarts.
            profile_dir = os.environ.get("BROWSER_PROFILE_DIR", "/app/data/workspaces/browser_profiles")
            os.makedirs(profile_dir, exist_ok=True)
            user_data_dir = os.path.join(profile_dir, self.id)
            self.user_data_dir = user_data_dir
            self.context = self.playwright.chromium.launch_persistent_context(
                user_data_dir,
                headless=True,
                viewport={"width": 1280, "height": 900},
                args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
            )
            self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
            self.page.goto(self.site_url, wait_until="domcontentloaded", timeout=60000)
            # Wait-for-settle: network idle + key login inputs before marking ready.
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
            self.status = "ready"
        except Exception as exc:
            self.status = "error"
            self.error = str(exc)

    def login(self, email, password, email_selector=None, password_selector=None, submit_selector=None):
        """Explicit login step: fill credentials, submit, wait for navigation/networkidle, save cookies."""
        with self._lock:
            if not self.page:
                return {"ok": False, "error": "Browser not ready"}
            try:
                em_sel = email_selector or "input[type=email], input[name=email], input[type=text]"
                pw_sel = password_selector or "input[type=password], input[name=password]"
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
        # save cookies back to SQLite immediately after login
        self.persist_cookies()
        return {"ok": True, "url": self.current_url()}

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

    def screenshot(self):
        with self._lock:
            if self.status == "error":
                return None, self.error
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
            return self.page.url if self.page else None
        except Exception:
            return None

    def interact(self, action, selector=None, text=None, x=None, y=None, url=None):
        with self._lock:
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
                self.page.wait_for_timeout(500)
                return {"ok": True, "url": self.page.url}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

    def get_cookies(self):
        with self._lock:
            if not self.context:
                return []
            try:
                raw = self.context.cookies()
            except Exception:
                return []
            out = []
            for c in raw:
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
            return out

    def close(self):
        with self._lock:
            for obj in (self.context, self.browser):
                try:
                    if obj:
                        obj.close()
                except Exception:
                    pass
            try:
                if self.playwright:
                    self.playwright.stop()
            except Exception:
                pass
            try:
                self.persist_cookies()
            except Exception:
                pass
            self.status = "closed"


_sessions = {}
_sessions_lock = threading.Lock()

DB_PATH = os.environ.get("BROWSER_SESSIONS_DB", "/app/data/workspaces/browser_sessions.db")


def _db_conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS browser_sessions ("
        "id TEXT PRIMARY KEY, site_url TEXT, account_label TEXT, "
        "created_at REAL, status TEXT, error TEXT, last_url TEXT)"
    )
    return conn


def _db_upsert(sess):
    try:
        conn = _db_conn()
        with conn:
            conn.execute(
                "INSERT INTO browser_sessions (id, site_url, account_label, created_at, status, error, last_url) "
                "VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET site_url=excluded.site_url, "
                "account_label=excluded.account_label, created_at=excluded.created_at, "
                "status=excluded.status, error=excluded.error, last_url=excluded.last_url",
                (sess.id, sess.site_url, sess.account_label, sess.created_at,
                 sess.status, sess.error, sess.current_url()),
            )
        conn.close()
    except Exception:
        pass


def _db_delete(sid):
    try:
        conn = _db_conn()
        with conn:
            conn.execute("DELETE FROM browser_sessions WHERE id=?", (sid,))
        conn.close()
    except Exception:
        pass


def _db_get(sid):
    try:
        conn = _db_conn()
        row = conn.execute(
            "SELECT id, site_url, account_label, created_at, status, error, last_url "
            "FROM browser_sessions WHERE id=?", (sid,)
        ).fetchone()
        conn.close()
        return row
    except Exception:
        return None


def create_session(site_url, account_label):
    sid = uuid.uuid4().hex[:12]
    sess = BrowserSession(sid, site_url, account_label)
    with _sessions_lock:
        _sessions[sid] = sess
    _db_upsert(sess)
    t = threading.Thread(target=sess.start, daemon=True)
    t.start()
    return sess


def get_session(sid):
    with _sessions_lock:
        sess = _sessions.get(sid)
    if sess is not None:
        return sess
    row = _db_get(sid)
    if not row:
        return None
    restored = BrowserSession(row[0], row[1], row[2])
    restored.created_at = row[3]
    restored.status = row[4] or "error"
    restored.error = row[5]
    with _sessions_lock:
        _sessions[sid] = restored
    return restored


def close_session(sid):
    sess = get_session(sid)
    if not sess:
        return False
    sess.close()
    with _sessions_lock:
        _sessions.pop(sid, None)
    _db_delete(sid)
    return True


def cleanup_old_sessions(max_age=1800):
    now = time.time()
    with _sessions_lock:
        stale = [sid for sid, s in _sessions.items() if now - s.created_at > max_age]
    for sid in stale:
        close_session(sid)
    try:
        conn = _db_conn()
        with conn:
            conn.execute("DELETE FROM browser_sessions WHERE created_at < ?", (now - max_age,))
        conn.close()
    except Exception:
        pass
