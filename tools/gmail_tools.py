# tools/gmail_tools.py
#
# Gmail read/send/manage tools via IMAP + SMTP.
#
# Multi-account support
# ─────────────────────
# The DEFAULT account uses SMTP_EMAIL / SMTP_PASSWORD.
#
# Additional accounts are configured with MAIL_<ALIAS>_EMAIL and
# MAIL_<ALIAS>_PASSWORD (alias is uppercased). Example:
#
#   MAIL_CLEAN_EMAIL=clean@ddeepcleaningservices.com
#   MAIL_CLEAN_PASSWORD=xxxx xxxx xxxx xxxx
#
# Every tool accepts an optional `account` parameter:
#   • account="clean"                        → alias lookup
#   • account="clean@ddeepcleaningservices.com" → email lookup
#   • account=""  (default)                  → SMTP_EMAIL
#
# Gmail "Send As" aliases — addresses verified on the DEFAULT account
# that can send without their own password — are listed in
# SMTP_SEND_AS as a comma-separated list. Passing one of those as
# `account` authenticates as SMTP_EMAIL and sets From: to the alias.
#
# All functions use IMAP UIDs (stable across sessions) rather than
# sequence numbers (which shift as messages arrive).
#
# Tools exposed (registry keys in gm.py):
#   list_mail_accounts   → "List Mail Accounts"
#   read_latest_emails   → "Read Gmail"
#   read_email           → "Read Email"
#   search_emails        → "Search Emails"
#   send_email           → "Send Gmail"
#   reply_to_email       → "Reply To Email"
#   forward_email        → "Forward Email"
#   list_gmail_folders   → "List Gmail Folders"
#   mark_email_read      → "Mark Email Read"
#   mark_email_unread    → "Mark Email Unread"
#   move_email_to_folder → "Move Email To Folder"
#   download_attachments → "Download Attachments"
#   delete_email         → "Delete Email"
#   unread_count         → "Unread Count"
import email
import imaplib
import mimetypes
import os
import re
import smtplib
from email import encoders
from email.header import decode_header
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid, parseaddr

from bs4 import BeautifulSoup
from crewai.tools import tool


# ──────────────────────────────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────────────────────────────
IMAP_TIMEOUT = 30
SMTP_TIMEOUT = 30
GMAIL_IMAP_HOST = "imap.gmail.com"
GMAIL_SMTP_HOST = "smtp.gmail.com"
GMAIL_SMTP_PORT = 587
TRASH_FOLDER = "[Gmail]/Trash"


# ──────────────────────────────────────────────────────────────────────
# Account resolution
# ──────────────────────────────────────────────────────────────────────
class _MailAccount:
    """Resolved credentials + From address for one account."""
    __slots__ = ("login_email", "login_password", "from_email", "alias")

    def __init__(self, login_email, login_password, from_email, alias):
        self.login_email = login_email
        self.login_password = login_password
        self.from_email = from_email
        self.alias = alias

    def __repr__(self):
        return f"<_MailAccount alias={self.alias!r} from={self.from_email!r}>"


def _iter_env_accounts():
    """
    Yield (alias, email, password) for every MAIL_<ALIAS>_EMAIL /
    MAIL_<ALIAS>_PASSWORD pair found in os.environ. Order is
    alphabetical by alias for determinism.
    """
    seen_aliases = set()
    for key in sorted(os.environ):
        if not key.startswith("MAIL_") or not key.endswith("_EMAIL"):
            continue
        alias = key[len("MAIL_"):-len("_EMAIL")]
        if not alias or alias in seen_aliases:
            continue
        seen_aliases.add(alias)
        pw_key = f"MAIL_{alias}_PASSWORD"
        pw = os.getenv(pw_key)
        if not pw:
            continue
        yield alias.lower(), os.environ[key], pw


def _iter_store_accounts():
    """Yield (alias, email) for accounts saved in the tenant secrets store.

    Reads WORKSPACE_ROOT/org_<id>/secrets.enc.json via the shared
    SecretsManager so the agent sees accounts saved from the dashboard.
    """
    try:
        import base64 as _b64
        import hashlib as _hashlib
        import importlib as _importlib
        from pathlib import Path as _Path
        ws_root = os.getenv("WORKSPACE_ROOT")
        org_id = os.getenv("ORG_ID")
        if not ws_root or not org_id:
            return
        tenant_root = _Path(ws_root) / f"org_{org_id}"
        sm_mod = _importlib.import_module("orchestration.secrets_manager")
        org_api_key = os.getenv("ORG_API_KEY")
        if org_api_key:
            key = _b64.urlsafe_b64encode(
                _hashlib.sha256(org_api_key.encode()).digest()
            )
        else:
            key = _b64.urlsafe_b64encode(
                _hashlib.sha256(f"sisqodataclub:{tenant_root}".encode()).digest()
            )
        sm = sm_mod.SecretsManager(str(tenant_root), key.decode())
        data = sm.load() or {}
        for k in sorted(data):
            if k.startswith("MAIL_") and k.endswith("_EMAIL"):
                alias = k[len("MAIL_"):-len("_EMAIL")].lower()
                email_addr = data.get(k, "")
                if email_addr:
                    yield alias, email_addr
    except Exception:
        return


def _iter_store_creds():
    """Yield (alias, email, password) for accounts saved in the tenant secrets store.

    Same SecretsManager/tenant_root lookup as _iter_store_accounts, but also
    returns the MAIL_<ALIAS>_PASSWORD value so the send path can authenticate.
    """
    try:
        import base64 as _b64
        import hashlib as _hashlib
        import importlib as _importlib
        from pathlib import Path as _Path
        ws_root = os.getenv("WORKSPACE_ROOT")
        org_id = os.getenv("ORG_ID")
        if not ws_root or not org_id:
            return
        tenant_root = _Path(ws_root) / f"org_{org_id}"
        sm_mod = _importlib.import_module("orchestration.secrets_manager")
        org_api_key = os.getenv("ORG_API_KEY")
        if org_api_key:
            key = _b64.urlsafe_b64encode(
                _hashlib.sha256(org_api_key.encode()).digest()
            )
        else:
            key = _b64.urlsafe_b64encode(
                _hashlib.sha256(f"sisqodataclub:{tenant_root}".encode()).digest()
            )
        sm = sm_mod.SecretsManager(str(tenant_root), key.decode())
        data = sm.load() or {}
        for k in sorted(data):
            if k.startswith("MAIL_") and k.endswith("_EMAIL"):
                alias = k[len("MAIL_"):-len("_EMAIL")].lower()
                email_addr = data.get(k, "")
                pw = data.get(f"MAIL_{alias.upper()}_PASSWORD", "")
                if email_addr and pw:
                    yield alias, email_addr, pw
    except Exception:
        return


def _store_smtp_defaults():
    """Return (SMTP_EMAIL, SMTP_PASSWORD) from the tenant secrets store."""
    try:
        import base64 as _b64
        import hashlib as _hashlib
        import importlib as _importlib
        from pathlib import Path as _Path
        ws_root = os.getenv("WORKSPACE_ROOT")
        org_id = os.getenv("ORG_ID")
        if not ws_root or not org_id:
            return "", ""
        tenant_root = _Path(ws_root) / f"org_{org_id}"
        sm_mod = _importlib.import_module("orchestration.secrets_manager")
        org_api_key = os.getenv("ORG_API_KEY")
        if org_api_key:
            key = _b64.urlsafe_b64encode(
                _hashlib.sha256(org_api_key.encode()).digest()
            )
        else:
            key = _b64.urlsafe_b64encode(
                _hashlib.sha256(f"sisqodataclub:{tenant_root}".encode()).digest()
            )
        sm = sm_mod.SecretsManager(str(tenant_root), key.decode())
        data = sm.load() or {}
        return data.get("SMTP_EMAIL", ""), data.get("SMTP_PASSWORD", "")
    except Exception:
        return "", ""


def _send_as_aliases():
    """Return the set of Send-As aliases (lowercased) from SMTP_SEND_AS."""
    raw = os.getenv("SMTP_SEND_AS", "") or ""
    return {a.strip().lower() for a in raw.split(",") if a.strip()}


def _resolve_account(name: str = "") -> _MailAccount:
    """
    Resolve an `account` argument into a _MailAccount.

    Rules, in order:
      1. Empty/None → the default account (SMTP_EMAIL / SMTP_PASSWORD).
      2. Alias with no '@' → look for MAIL_<ALIAS>_EMAIL.
      3. Any value that matches an existing MAIL_*_EMAIL → that account.
      4. Any value that matches SMTP_EMAIL → the default account,
         with From: set to the value.
      5. Any value in SMTP_SEND_AS → default login, From: set to value.

    Raises ValueError with a helpful message if nothing matches.
    """
    raw = (name or "").strip()
    lname = raw.lower()

    # 1. Default
    if not raw:
        user = os.getenv("SMTP_EMAIL")
        pwd = os.getenv("SMTP_PASSWORD")
        if not user or not pwd:
            _su, _sp = _store_smtp_defaults()
            user = user or _su
            pwd = pwd or _sp
        if not user or not pwd:
            raise ValueError(
                "No SMTP_EMAIL / SMTP_PASSWORD configured and no "
                "`account` argument given."
            )
        return _MailAccount(user, pwd, user, alias="default")

    # 2. Bare alias — MAIL_<ALIAS>_EMAIL
    if "@" not in raw:
        prefix = f"MAIL_{lname.upper()}_"
        user = os.getenv(prefix + "EMAIL")
        pwd = os.getenv(prefix + "PASSWORD")
        if user and pwd:
            return _MailAccount(user, pwd, user, alias=lname)
        for _a, _e, _p in _iter_store_creds():
            if _a == lname:
                return _MailAccount(_e, _p, _e, alias=lname)
        # Fall through to the "unknown" error below.

    # 3. Match against any MAIL_*_EMAIL
    for alias, email_addr, pwd in _iter_env_accounts():
        if email_addr.lower() == lname:
            return _MailAccount(email_addr, pwd, email_addr, alias=alias)
    for alias, email_addr, pwd in _iter_store_creds():
        if email_addr.lower() == lname:
            return _MailAccount(email_addr, pwd, email_addr, alias=alias)

    # 4. Matches the default SMTP_EMAIL
    default_user = os.getenv("SMTP_EMAIL")
    default_pwd = os.getenv("SMTP_PASSWORD")
    if not default_user or not default_pwd:
        _su, _sp = _store_smtp_defaults()
        default_user = default_user or _su
        default_pwd = default_pwd or _sp
    if default_user and default_pwd and default_user.lower() == lname:
        return _MailAccount(default_user, default_pwd, default_user, alias="default")

    # 5. Send-As alias on the default account
    if lname in _send_as_aliases():
        if not default_user or not default_pwd:
            raise ValueError(
                f"'{raw}' is listed in SMTP_SEND_AS but "
                "SMTP_EMAIL / SMTP_PASSWORD are not set."
            )
        return _MailAccount(default_user, default_pwd, raw, alias=lname)

    known = sorted({a for a, _, _ in _iter_env_accounts()} | {a for a, _, _ in _iter_store_creds()})
    raise ValueError(
        f"Unknown mail account '{raw}'. "
        f"Known aliases: {known or ['(none)']}. "
        "Use list_mail_accounts to see the full list."
    )


# ──────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────
def _log(tool_name: str, detail: str) -> None:
    """Lazy log helper — avoids circular import with empire_tools."""
    try:
        from empire_tools import log_agent_action
        log_agent_action(tool_name, detail)
    except Exception:
        pass


def _imap(account: str = ""):
    """
    Return (mail, resolved_account, None) with a connected IMAP
    session, or (None, None, error_string) on failure.
    """
    try:
        acct = _resolve_account(account)
    except ValueError as e:
        return None, None, f"❌ {e}"

    try:
        mail = imaplib.IMAP4_SSL(GMAIL_IMAP_HOST, timeout=IMAP_TIMEOUT)
        mail.login(acct.login_email, acct.login_password)
        return mail, acct, None
    except imaplib.IMAP4.error as e:
        msg = str(e)
        if "AUTHENTICATIONFAILED" in msg or "Invalid credentials" in msg:
            return None, None, (
                f"❌ Gmail authentication failed for {acct.login_email}. "
                "The app password is wrong or revoked. Regenerate at "
                "https://myaccount.google.com/apppasswords and update "
                "the corresponding env var."
            )
        return None, None, f"❌ Gmail IMAP error: {e}"
    except Exception as e:
        return None, None, f"❌ Gmail IMAP connection failed: {e}"


def _smtp(account: str = ""):
    """
    Return (server, resolved_account, None) with a connected SMTP
    session, or (None, None, error_string).
    """
    try:
        acct = _resolve_account(account)
    except ValueError as e:
        return None, None, f"❌ {e}"

    try:
        server = smtplib.SMTP(GMAIL_SMTP_HOST, GMAIL_SMTP_PORT, timeout=SMTP_TIMEOUT)
        server.starttls()
        server.login(acct.login_email, acct.login_password)
        return server, acct, None
    except smtplib.SMTPAuthenticationError:
        return None, None, (
            f"❌ Gmail authentication failed for {acct.login_email}. "
            "The app password is wrong or revoked."
        )
    except Exception as e:
        return None, None, f"❌ Gmail SMTP connection failed: {e}"


def _decode_header(raw: str) -> str:
    """Best-effort decode of a MIME header value to str."""
    if not raw:
        return ""
    try:
        parts = decode_header(raw)
        out = []
        for value, enc in parts:
            if isinstance(value, bytes):
                out.append(value.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(value)
        return "".join(out)
    except Exception:
        return str(raw)


def _html_to_text(html: str) -> str:
    """Convert HTML to readable plain text using BeautifulSoup."""
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()

    for junk in soup(["script", "style", "nav", "footer", "header", "noscript"]):
        junk.decompose()

    for br in soup.find_all("br"):
        br.replace_with("\n")
    for block in soup.find_all(
        ["p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"]
    ):
        block.append("\n")

    text = soup.get_text(separator="")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_body(msg) -> str:
    """Return the best-effort plain-text body of an email."""
    plain, html = "", ""

    for part in msg.walk():
        ctype = part.get_content_type()
        disp  = str(part.get("Content-Disposition") or "")
        if "attachment" in disp:
            continue

        try:
            payload = part.get_payload(decode=True)
        except Exception:
            payload = None
        if not payload:
            continue

        charset = part.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset, errors="replace")
        except (LookupError, UnicodeDecodeError):
            text = payload.decode("utf-8", errors="replace")

        if ctype == "text/plain" and not plain:
            plain = text
        elif ctype == "text/html" and not html:
            html = text

    if plain.strip():
        return plain

    if html.strip():
        return _html_to_text(html)

    if not msg.is_multipart():
        try:
            payload = msg.get_payload(decode=True)
            if payload:
                charset = msg.get_content_charset() or "utf-8"
                return payload.decode(charset, errors="replace")
        except Exception:
            pass

    return ""


def _list_attachments(msg) -> list:
    """Return [(filename, raw_bytes, content_type), ...] for each attachment."""
    out = []
    for part in msg.walk():
        disp = str(part.get("Content-Disposition") or "")
        if "attachment" not in disp:
            continue
        fname = _decode_header(part.get_filename() or "attachment")
        ctype = part.get_content_type() or "application/octet-stream"
        payload = part.get_payload(decode=True)
        if payload is not None:
            out.append((fname, payload, ctype))
    return out


def _safe_filename(name: str) -> str:
    """Strip any path components and illegal characters from a filename."""
    name = os.path.basename(name or "")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    name = name.strip(" .") or "attachment"
    return name[:200]


def _attach_file(msg: MIMEMultipart, path: str) -> bool:
    """Attach a local file to a MIMEMultipart message."""
    if not os.path.isfile(path):
        return False
    ctype, _ = mimetypes.guess_type(path)
    maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
    with open(path, "rb") as f:
        part = MIMEBase(maintype, subtype)
        part.set_payload(f.read())
    encoders.encode_base64(part)
    part.add_header(
        "Content-Disposition",
        f'attachment; filename="{os.path.basename(path)}"',
    )
    msg.attach(part)
    return True


def _move_uid(mail, uid: str, folder: str) -> tuple:
    """Copy `uid` to `folder` then expunge from the current folder."""
    status, _ = mail.uid("COPY", str(uid).strip(), folder)
    if status != "OK":
        return False, f"Could not copy UID {uid} to '{folder}'."
    mail.uid("STORE", str(uid).strip(), "+FLAGS", "(\\Deleted)")
    mail.expunge()
    return True, ""


# ──────────────────────────────────────────────────────────────────────
# 📇 LIST MAIL ACCOUNTS
# ──────────────────────────────────────────────────────────────────────
@tool("List Mail Accounts")
def list_mail_accounts():
    """
    List every configured mail account.

    Returns the default account, any MAIL_<ALIAS>_EMAIL accounts, and
    any Send-As aliases listed in SMTP_SEND_AS. Use the alias (or the
    full address) as the `account` argument on any other mail tool.

    Passwords are never shown.
    """
    _log("List Mail Accounts", "")

    lines = []

    default_email = os.getenv("SMTP_EMAIL")
    if default_email:
        lines.append(f"  • default → {default_email}")

    for alias, email_addr, _pwd in _iter_env_accounts():
        lines.append(f"  • {alias} → {email_addr}")

    # Also read accounts saved from the dashboard (tenant secrets store).
    seen_emails = set()
    if default_email:
        seen_emails.add(default_email.lower())
    for _a, _e, _p in _iter_env_accounts():
        seen_emails.add(_e.lower())
    for alias, email_addr in _iter_store_accounts():
        if email_addr.lower() in seen_emails:
            continue
        seen_emails.add(email_addr.lower())
        lines.append(f"  • {alias} → {email_addr}")

    send_as = _send_as_aliases()
    if send_as:
        default_label = default_email or "(SMTP_EMAIL not set)"
        for addr in sorted(send_as):
            lines.append(f"  • {addr} → (Send-As alias on {default_label})")

    if not lines:
        return (
            "❌ No mail accounts configured. "
            "Set SMTP_EMAIL / SMTP_PASSWORD in .env, or add "
            "MAIL_<ALIAS>_EMAIL / MAIL_<ALIAS>_PASSWORD pairs."
        )

    return "📇 Configured mail accounts:\n" + "\n".join(lines)


# ──────────────────────────────────────────────────────────────────────
# 📧 READ LATEST EMAILS
# ──────────────────────────────────────────────────────────────────────
@tool("Read Gmail")
def read_latest_emails(
    search_keyword: str = "ALL",
    limit: int = 5,
    account: str = "",
):
    """
    Reads the latest emails from Gmail using IMAP.

    Args:
      search_keyword: Filter (e.g. 'Indeed', 'Password',
                      'from:hr@company.com'). Default 'ALL'.
      limit:          Max results (default 5).
      account:        Which mailbox to read. Leave empty for the
                      default account. Use an alias from
                      list_mail_accounts, or a full email address.

    Each result block includes a UID — pass that UID to read_email,
    reply_to_email, mark_email_read, download_attachments, or
    move_email_to_folder.
    """
    _log("Read Gmail", f"Keyword: {search_keyword} | Limit: {limit} | Account: {account or 'default'}")

    mail, acct, err = _imap(account)
    if err:
        return err

    try:
        mail.select("inbox")
        criteria = (
            f'(TEXT "{search_keyword}")' if search_keyword != "ALL" else "ALL"
        )
        status, data = mail.uid("SEARCH", None, criteria)
        if status != "OK" or not data[0]:
            mail.logout()
            return f"📭 No emails found matching '{search_keyword}' in {acct.from_email}."

        uids = data[0].split()[-limit:]
        blocks = []
        for uid in reversed(uids):
            status, msg_data = mail.uid("FETCH", uid, "(RFC822)")
            if status != "OK":
                continue
            for part in msg_data:
                if not isinstance(part, tuple):
                    continue
                msg = email.message_from_bytes(part[1])
                subject = _decode_header(msg.get("Subject", "No Subject"))
                sender  = _decode_header(msg.get("From", "?"))
                date    = msg.get("Date", "?")
                body    = _extract_body(msg)
                atts    = [name for name, _, _ in _list_attachments(msg)]
                att_line = f"\nATTACHMENTS: {', '.join(atts)}" if atts else ""
                blocks.append(
                    f"📩 UID: {uid.decode()}\n"
                    f"SUBJECT: {subject}\n"
                    f"FROM: {sender}\n"
                    f"DATE: {date}{att_line}\n"
                    f"BODY:\n{body[:1000]}"
                    f"{'...[truncated, use read_email for full body]' if len(body) > 1000 else ''}\n"
                    f"{'-'*50}"
                )
        mail.logout()
        return "\n".join(blocks) if blocks else "📭 No emails fetched."

    except Exception as e:
        return f"❌ Gmail IMAP Error: {e}"


# ──────────────────────────────────────────────────────────────────────
# 📖 READ ONE EMAIL
# ──────────────────────────────────────────────────────────────────────
@tool("Read Email")
def read_email(uid: str, account: str = ""):
    """
    Read the full body of one email by UID.

    Args:
      uid:     The email UID (from read_latest_emails or search_emails).
      account: Which mailbox. Empty = default.
    """
    _log("Read Email", f"UID: {uid} | Account: {account or 'default'}")

    mail, acct, err = _imap(account)
    if err:
        return err

    try:
        mail.select("inbox")
        status, msg_data = mail.uid("FETCH", str(uid).strip(), "(RFC822)")
        if status != "OK":
            mail.logout()
            return f"❌ Could not fetch UID {uid}."

        for part in msg_data:
            if not isinstance(part, tuple):
                continue
            msg = email.message_from_bytes(part[1])
            subject = _decode_header(msg.get("Subject", "No Subject"))
            sender  = _decode_header(msg.get("From", "?"))
            to      = _decode_header(msg.get("To", "?"))
            cc      = _decode_header(msg.get("Cc", "") or "")
            date    = msg.get("Date", "?")
            msg_id  = msg.get("Message-ID", "")
            body    = _extract_body(msg)
            atts    = _list_attachments(msg)

            att_section = ""
            if atts:
                att_section = "\nATTACHMENTS:\n" + "\n".join(
                    f"  • {name} ({ctype}, {len(data):,} bytes)"
                    for name, data, ctype in atts
                )
                att_section += (
                    "\n  (use Download Attachments to save them to disk)"
                )

            mail.logout()
            return (
                f"📩 UID: {uid}\n"
                f"SUBJECT: {subject}\n"
                f"FROM: {sender}\n"
                f"TO: {to}\n"
                + (f"CC: {cc}\n" if cc else "")
                + f"DATE: {date}\n"
                f"MESSAGE-ID: {msg_id}"
                f"{att_section}\n\n"
                f"BODY:\n{body}"
            )

        mail.logout()
        return f"❌ UID {uid} returned no parsable message."

    except Exception as e:
        return f"❌ Read Email Error: {e}"


# ──────────────────────────────────────────────────────────────────────
# 🔎 SEARCH EMAILS
# ──────────────────────────────────────────────────────────────────────
@tool("Search Emails")
def search_emails(
    from_: str = "",
    subject: str = "",
    since: str = "",
    before: str = "",
    unread_only: bool = False,
    limit: int = 10,
    account: str = "",
):
    """
    Structured IMAP search across the inbox.

    Args:
      from_:       Sender substring.
      subject:     Subject substring.
      since:       Date filter 'DD-Mon-YYYY'.
      before:      Date filter 'DD-Mon-YYYY'.
      unread_only: Only unread.
      limit:       Max results (default 10).
      account:     Which mailbox. Empty = default.
    """
    _log("Search Emails", f"from={from_} subj={subject} since={since} "
                          f"before={before} unread={unread_only} "
                          f"account={account or 'default'}")

    mail, acct, err = _imap(account)
    if err:
        return err

    try:
        mail.select("inbox")
        parts = []
        if from_:       parts.append(f'FROM "{from_}"')
        if subject:     parts.append(f'SUBJECT "{subject}"')
        if since:       parts.append(f'SINCE {since}')
        if before:      parts.append(f'BEFORE {before}')
        if unread_only: parts.append("UNSEEN")
        criteria = " ".join(parts) if parts else "ALL"

        status, data = mail.uid("SEARCH", None, criteria)
        if status != "OK" or not data[0]:
            mail.logout()
            return f"📭 No emails matched: {criteria} in {acct.from_email}"

        uids = data[0].split()[-limit:]
        blocks = []
        for uid in reversed(uids):
            status, msg_data = mail.uid("FETCH", uid, "(RFC822)")
            if status != "OK":
                continue
            for part in msg_data:
                if not isinstance(part, tuple):
                    continue
                msg = email.message_from_bytes(part[1])
                subject_val = _decode_header(msg.get("Subject", "No Subject"))
                sender      = _decode_header(msg.get("From", "?"))
                date        = msg.get("Date", "?")
                body        = _extract_body(msg)
                blocks.append(
                    f"📩 UID: {uid.decode()}\n"
                    f"SUBJECT: {subject_val}\n"
                    f"FROM: {sender}\n"
                    f"DATE: {date}\n"
                    f"BODY:\n{body[:400]}"
                    f"{'...' if len(body) > 400 else ''}\n"
                    f"{'-'*50}"
                )
        mail.logout()
        return f"🔎 {len(blocks)} match(es) for: {criteria}\n\n" + "\n".join(blocks)

    except Exception as e:
        return f"❌ Search Emails Error: {e}"


# ──────────────────────────────────────────────────────────────────────
# 📥 DOWNLOAD ATTACHMENTS
# ──────────────────────────────────────────────────────────────────────
@tool("Download Attachments")
def download_attachments(uid: str, dest_dir: str = "downloads", account: str = ""):
    """
    Download every attachment from the email with the given UID to disk.

    Args:
      uid:      UID of the email.
      dest_dir: Directory to save into, relative to the workspace root.
      account:  Which mailbox. Empty = default.
    """
    _log("Download Attachments", f"UID: {uid} | dest={dest_dir} | Account: {account or 'default'}")

    mail, acct, err = _imap(account)
    if err:
        return err

    try:
        mail.select("inbox")
        status, msg_data = mail.uid("FETCH", str(uid).strip(), "(RFC822)")
        if status != "OK":
            mail.logout()
            return f"❌ Could not fetch UID {uid}."

        msg = None
        for part in msg_data:
            if isinstance(part, tuple):
                msg = email.message_from_bytes(part[1])
                break
        mail.logout()
        if msg is None:
            return f"❌ UID {uid} could not be parsed."

        attachments = _list_attachments(msg)
        if not attachments:
            return f"📭 UID {uid} has no attachments."

        target_dir = dest_dir
        if not os.path.isabs(target_dir):
            target_dir = os.path.join(os.getcwd(), target_dir)
        os.makedirs(target_dir, exist_ok=True)

        written = []
        for fname, data, _ctype in attachments:
            safe = _safe_filename(fname)
            path = os.path.join(target_dir, safe)
            base, ext = os.path.splitext(path)
            n = 1
            while os.path.exists(path):
                path = f"{base}_{n}{ext}"
                n += 1
            with open(path, "wb") as f:
                f.write(data)
            written.append((path, len(data)))

        lines = [f"✅ Downloaded {len(written)} attachment(s) from UID {uid}:"]
        for path, size in written:
            lines.append(f"  • {path} ({size:,} bytes)")
        lines.append(
            "\nUse file_manager(action=\"read\", path=\"...\") to read "
            "text-based files. PDFs and spreadsheets cannot be read "
            "by the file tool."
        )
        return "\n".join(lines)

    except Exception as e:
        return f"❌ Download Attachments Error: {e}"


# ──────────────────────────────────────────────────────────────────────
# 📤 SEND EMAIL
# ──────────────────────────────────────────────────────────────────────
@tool("Send Gmail")
def send_email(
    to_email: str,
    subject: str,
    body: str,
    attachments: list = None,
    cc: list = None,
    bcc: list = None,
    html: bool = False,
    account: str = "",
):
    """
    Sends an email using Gmail SMTP.

    Args:
      to_email:    Recipient address.
      subject:     Subject line.
      body:        Email body. If html=True, may contain HTML.
      attachments: Optional list of local file paths.
      cc:          Optional list of CC recipients.
      bcc:         Optional list of BCC recipients.
      html:        Send as HTML if true.
      account:     Which account to send as. Empty = default.
                   Use an alias from list_mail_accounts, a full
                   email address from MAIL_<ALIAS>_EMAIL, or a
                   Send-As alias listed in SMTP_SEND_AS.
    """
    _log("Send Gmail", f"To: {to_email} | Subject: {subject} "
                       f"| account={account or 'default'}")

    server, acct, err = _smtp(account)
    if err:
        return err

    try:
        msg = MIMEMultipart()
        msg["From"]    = acct.from_email
        msg["To"]      = to_email
        msg["Subject"] = subject
        msg["Date"]    = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid()
        if cc:
            msg["Cc"] = ", ".join(cc)

        subtype = "html" if html else "plain"
        msg.attach(MIMEText(body, subtype))

        attached, missing = [], []
        for path in (attachments or []):
            if _attach_file(msg, path):
                attached.append(os.path.basename(path))
            else:
                missing.append(path)

        envelope = [to_email] + list(cc or []) + list(bcc or [])
        server.send_message(msg, to_addrs=envelope)
        server.quit()

        result = f"✅ Email sent to {to_email} — subject '{subject}'\n   From: {acct.from_email}"
        if cc:
            result += f"\n   CC: {', '.join(cc)}"
        if bcc:
            result += f"\n   BCC: {', '.join(bcc)} (not shown in headers)"
        if attached:
            result += f"\n   Attached: {', '.join(attached)}"
        if missing:
            result += f"\n   ⚠️  Missing files (not attached): {', '.join(missing)}"
        return result

    except Exception as e:
        try:
            server.quit()
        except Exception:
            pass
        return f"❌ Gmail SMTP Error: {e}"


# ──────────────────────────────────────────────────────────────────────
# ↩️  REPLY TO EMAIL
# ──────────────────────────────────────────────────────────────────────
@tool("Reply To Email")
def reply_to_email(
    uid: str,
    body: str,
    reply_all: bool = False,
    attachments: list = None,
    account: str = "",
):
    """
    Reply to an existing email, keeping the thread intact.

    Args:
      uid:         UID of the email being replied to.
      body:        Plain-text reply body.
      reply_all:   Include every original To/Cc recipient (minus self).
      attachments: Optional list of local file paths to attach.
      account:     Which account to reply as. Empty = default.
    """
    _log("Reply To Email", f"UID: {uid} reply_all={reply_all} "
                           f"account={account or 'default'}")

    server, acct, err = _smtp(account)
    if err:
        return err

    mail, _, err = _imap(account)
    if err:
        try:
            server.quit()
        except Exception:
            pass
        return err

    try:
        mail.select("inbox")
        status, msg_data = mail.uid("FETCH", str(uid).strip(), "(RFC822)")
        if status != "OK":
            mail.logout()
            server.quit()
            return f"❌ Could not fetch UID {uid}."

        original = None
        for part in msg_data:
            if isinstance(part, tuple):
                original = email.message_from_bytes(part[1])
                break
        mail.logout()
        if original is None:
            server.quit()
            return f"❌ UID {uid} could not be parsed."

        orig_subject = _decode_header(original.get("Subject", ""))
        orig_msgid   = original.get("Message-ID", "")
        orig_refs    = original.get("References", "")
        orig_from    = original.get("From", "")
        reply_to_hdr = original.get("Reply-To") or orig_from

        to_addrs = []
        if reply_to_hdr:
            to_addrs.append(parseaddr(reply_to_hdr)[1] or reply_to_hdr)
        if reply_all:
            for hdr in ("To", "Cc"):
                for addr in (_decode_header(original.get(hdr, "") or "")).split(","):
                    a = parseaddr(addr.strip())[1]
                    if a and a != acct.from_email and a not in to_addrs:
                        to_addrs.append(a)

        subject = orig_subject if orig_subject.lower().startswith("re:") \
                  else f"Re: {orig_subject}"

        msg = MIMEMultipart()
        msg["From"]    = acct.from_email
        msg["To"]      = ", ".join(to_addrs) if to_addrs else acct.from_email
        msg["Subject"] = subject
        msg["Date"]    = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid()
        if orig_msgid:
            msg["In-Reply-To"] = orig_msgid
            msg["References"] = f"{orig_refs} {orig_msgid}".strip()
        msg.attach(MIMEText(body, "plain"))

        attached, missing = [], []
        for path in (attachments or []):
            if _attach_file(msg, path):
                attached.append(os.path.basename(path))
            else:
                missing.append(path)

        server.send_message(msg)
        server.quit()

        result = (
            f"✅ Reply sent to {', '.join(to_addrs) or acct.from_email} "
            f"(subject '{subject}')\n   From: {acct.from_email}"
        )
        if attached:
            result += f"\n   Attached: {', '.join(attached)}"
        if missing:
            result += f"\n   ⚠️  Missing files (not attached): {', '.join(missing)}"
        return result

    except Exception as e:
        try:
            server.quit()
        except Exception:
            pass
        return f"❌ Reply Error: {e}"


# ──────────────────────────────────────────────────────────────────────
# ➡️  FORWARD EMAIL
# ──────────────────────────────────────────────────────────────────────
@tool("Forward Email")
def forward_email(uid: str, to_email: str, note: str = "", account: str = ""):
    """
    Forward an email to a new recipient.

    Args:
      uid:      UID of the email being forwarded.
      to_email: Recipient address.
      note:     Optional note to prepend above the forwarded content.
      account:  Which account to forward as. Empty = default.
    """
    _log("Forward Email", f"UID: {uid} → {to_email} account={account or 'default'}")

    server, acct, err = _smtp(account)
    if err:
        return err

    mail, _, err = _imap(account)
    if err:
        try:
            server.quit()
        except Exception:
            pass
        return err

    try:
        mail.select("inbox")
        status, msg_data = mail.uid("FETCH", str(uid).strip(), "(RFC822)")
        if status != "OK":
            mail.logout()
            server.quit()
            return f"❌ Could not fetch UID {uid}."

        original = None
        for part in msg_data:
            if isinstance(part, tuple):
                original = email.message_from_bytes(part[1])
                break
        mail.logout()
        if original is None:
            server.quit()
            return f"❌ UID {uid} could not be parsed."

        orig_subject = _decode_header(original.get("Subject", ""))
        orig_from    = _decode_header(original.get("From", ""))
        orig_date    = original.get("Date", "")
        orig_body    = _extract_body(original)

        subject = orig_subject if orig_subject.lower().startswith("fwd:") \
                  else f"Fwd: {orig_subject}"

        forwarded = (
            (f"{note}\n\n" if note else "")
            + "---------- Forwarded message ----------\n"
            + f"From: {orig_from}\n"
            + f"Date: {orig_date}\n"
            + f"Subject: {orig_subject}\n\n"
            + orig_body
        )

        msg = MIMEMultipart()
        msg["From"]    = acct.from_email
        msg["To"]      = to_email
        msg["Subject"] = subject
        msg["Date"]    = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid()
        msg.attach(MIMEText(forwarded, "plain"))

        server.send_message(msg)
        server.quit()

        return f"✅ Forwarded UID {uid} to {to_email} from {acct.from_email}"

    except Exception as e:
        try:
            server.quit()
        except Exception:
            pass
        return f"❌ Forward Error: {e}"


# ──────────────────────────────────────────────────────────────────────
# 🗂️  LIST FOLDERS
# ──────────────────────────────────────────────────────────────────────
@tool("List Gmail Folders")
def list_gmail_folders(account: str = ""):
    """
    List IMAP folders (Gmail labels) for the given account.
    Empty `account` uses the default.
    """
    _log("List Gmail Folders", f"Account: {account or 'default'}")

    mail, _, err = _imap(account)
    if err:
        return err

    try:
        status, data = mail.list()
        mail.logout()
        if status != "OK":
            return "❌ Could not list folders."

        lines = []
        for raw in data:
            if not raw:
                continue
            try:
                text = raw.decode(errors="replace")
            except Exception:
                text = str(raw)
            parts = text.rsplit('"', 2)
            name = parts[1] if len(parts) >= 2 else text
            lines.append(f"  • {name}")
        return "📁 Gmail folders:\n" + "\n".join(sorted(lines))

    except Exception as e:
        return f"❌ List Folders Error: {e}"


# ──────────────────────────────────────────────────────────────────────
# ✅ MARK READ / UNREAD
# ──────────────────────────────────────────────────────────────────────
@tool("Mark Email Read")
def mark_email_read(uid: str, account: str = ""):
    """Mark an email as read by UID. Empty `account` = default."""
    _log("Mark Email Read", f"UID: {uid} account={account or 'default'}")
    mail, _, err = _imap(account)
    if err:
        return err
    try:
        mail.select("inbox")
        status, _ = mail.uid("STORE", str(uid).strip(), "+FLAGS", "(\\Seen)")
        mail.logout()
        return (
            f"✅ Marked UID {uid} as read."
            if status == "OK"
            else f"❌ Could not mark UID {uid} as read."
        )
    except Exception as e:
        return f"❌ Mark Read Error: {e}"


@tool("Mark Email Unread")
def mark_email_unread(uid: str, account: str = ""):
    """Mark an email as unread by UID. Empty `account` = default."""
    _log("Mark Email Unread", f"UID: {uid} account={account or 'default'}")
    mail, _, err = _imap(account)
    if err:
        return err
    try:
        mail.select("inbox")
        status, _ = mail.uid("STORE", str(uid).strip(), "-FLAGS", "(\\Seen)")
        mail.logout()
        return (
            f"✅ Marked UID {uid} as unread."
            if status == "OK"
            else f"❌ Could not mark UID {uid} as unread."
        )
    except Exception as e:
        return f"❌ Mark Unread Error: {e}"


# ──────────────────────────────────────────────────────────────────────
# 📦 MOVE EMAIL TO FOLDER
# ──────────────────────────────────────────────────────────────────────
@tool("Move Email To Folder")
def move_email_to_folder(uid: str, folder: str, account: str = ""):
    """
    Move an email to a folder / apply a Gmail label.

    Common folders:
      '[Gmail]/All Mail' — archive
      '[Gmail]/Trash'    — delete
      '[Gmail]/Spam'     — spam
      Any custom label   — e.g. 'Work', 'Receipts'

    Empty `account` = default.
    """
    _log("Move Email To Folder", f"UID: {uid} → {folder} account={account or 'default'}")

    mail, _, err = _imap(account)
    if err:
        return err

    try:
        mail.select("inbox")
        ok, why = _move_uid(mail, uid, folder)
        mail.logout()
        if not ok:
            return (
                f"❌ {why} "
                f"Use list_gmail_folders to check the exact folder name."
            )
        return f"✅ Moved UID {uid} to '{folder}'."

    except Exception as e:
        return f"❌ Move Error: {e}"


# ──────────────────────────────────────────────────────────────────────
# 🗑️  DELETE EMAIL
# ──────────────────────────────────────────────────────────────────────
@tool("Delete Email")
def delete_email(uid: str, account: str = ""):
    """
    Delete an email by moving it to [Gmail]/Trash.
    Empty `account` = default.
    """
    _log("Delete Email", f"UID: {uid} account={account or 'default'}")

    mail, _, err = _imap(account)
    if err:
        return err

    try:
        mail.select("inbox")
        ok, why = _move_uid(mail, uid, TRASH_FOLDER)
        mail.logout()
        if not ok:
            return f"❌ {why}"
        return f"🗑️ Moved UID {uid} to Trash."

    except Exception as e:
        return f"❌ Delete Error: {e}"


# ──────────────────────────────────────────────────────────────────────
# 📬 UNREAD COUNT
# ──────────────────────────────────────────────────────────────────────
@tool("Unread Count")
def unread_count(account: str = ""):
    """
    Return the number of unread messages in the inbox.
    Empty `account` = default.
    """
    _log("Unread Count", f"Account: {account or 'default'}")

    mail, acct, err = _imap(account)
    if err:
        return err

    try:
        mail.select("inbox")
        status, data = mail.uid("SEARCH", None, "UNSEEN")
        mail.logout()
        if status != "OK":
            return "❌ Could not count unread messages."
        uids = (data[0].split() if data and data[0] else [])
        n = len(uids)
        if n == 0:
            return f"📭 No unread messages in {acct.from_email}."
        return f"📬 {n} unread message{'s' if n != 1 else ''} in {acct.from_email}."

    except Exception as e:
        return f"❌ Unread Count Error: {e}"
