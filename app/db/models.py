# app/db/models.py
import uuid
import secrets
from sqlalchemy import Column, String, DateTime, Text, Boolean
from datetime import datetime
from app.db.session import Base

class Organization(Base):
    __tablename__ = "organizations"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name = Column(String, nullable=False)
    api_key = Column(String, unique=True, index=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    account_label = Column(String, nullable=True, index=True)
    ceo_name = Column(String, nullable=True)

    @staticmethod
    def generate_api_key():
        return f"emp_live_{secrets.token_urlsafe(32)}"


class SessionCookie(Base):
    """Per-organisation stored browser session cookies."""
    __tablename__ = "session_cookies"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    org_id = Column(String(36), index=True, nullable=False)
    name = Column(String, nullable=False)
    domain = Column(String, nullable=False)
    path = Column(String, default="/")
    value = Column(Text, nullable=False)
    http_only = Column(Boolean, default=False)
    secure = Column(Boolean, default=False)
    same_site = Column(String, nullable=True)
    expiration_date = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    account_label = Column(String, nullable=True, index=True)
