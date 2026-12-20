"""Shared session-cookie store helpers.

Single source of truth for upserting browser cookies into the org's
SessionCookie table (session_cookies, keyed by org_id/domain/name/path).
Used by:
  - POST /api/v1/dashboard/browser/finish (explicit Finish)
  - POST /api/v1/dashboard/cookies/import (guided login import)
  - services.server_browser.BrowserSession.persist_cookies (login/close auto-save)
"""
from datetime import datetime

from app.db.models import SessionCookie
from app.db.session import SessionLocal


def parse_cookie_expiry(raw):
    """Convert a browser-export expirationDate (epoch seconds) to datetime."""
    if raw is None:
        return None
    try:
        val = float(raw)
    except Exception:
        return None
    if val <= 0:
        return None
    try:
        return datetime.utcfromtimestamp(val)
    except Exception:
        return None


def upsert_session_cookies(org_id, cookies, account_label=None, db=None):
    """Upsert a list of browser cookie dicts into session_cookies.

    Keyed by (org_id, domain, name, path). Returns the number of cookies saved.
    If `db` is None a short-lived SessionLocal is created and closed.
    """
    if not org_id:
        return 0
    label = (account_label or "").strip()
    own_db = db is None
    if own_db:
        db = SessionLocal()
    saved = 0
    try:
        for raw in cookies or []:
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip()
            domain = str(raw.get("domain") or "").strip()
            if not name or not domain:
                continue
            path = str(raw.get("path") or "/").strip() or "/"
            value = raw.get("value")
            value = "" if value is None else str(value)
            same_site = raw.get("sameSite")
            exp = parse_cookie_expiry(raw.get("expirationDate"))
            existing = db.query(SessionCookie).filter(
                SessionCookie.org_id == org_id,
                SessionCookie.domain == domain,
                SessionCookie.name == name,
                SessionCookie.path == path,
            ).first()
            if existing:
                existing.value = value
                existing.http_only = bool(raw.get("httpOnly", False))
                existing.secure = bool(raw.get("secure", False))
                existing.same_site = same_site
                existing.expiration_date = exp
                if label:
                    existing.account_label = label
            else:
                db.add(SessionCookie(
                    org_id=org_id,
                    name=name,
                    domain=domain,
                    path=path,
                    value=value,
                    http_only=bool(raw.get("httpOnly", False)),
                    secure=bool(raw.get("secure", False)),
                    same_site=same_site,
                    expiration_date=exp,
                    account_label=label or None,
                ))
            saved += 1
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        if own_db:
            db.close()
    return saved
