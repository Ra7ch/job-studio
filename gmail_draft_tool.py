"""Draft-only Email Tool (Gmail Drafts, Generic IMAP Drafts, or Zero-Config .eml Export).

NEVER sends emails — only appends to your Drafts folder (via IMAP) OR saves ready-to-open
RFC-822 .eml draft files with attachments into <DATA_DIR>/drafts_eml/ if no IMAP/Gmail
credentials are configured.
Supports follow-up threading headers (`In-Reply-To`, `References`, `Re:` subject) and live
IMAP sent/drafts deduplication.
"""

from __future__ import annotations

import email.utils
import imaplib
import json
import mimetypes
import os
import re
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

IMAP_HOST = os.getenv("IMAP_HOST", "imap.gmail.com")
IMAP_PORT = int(os.getenv("IMAP_PORT", "993") or "993")

PUBLIC_WEBMAIL_DOMAINS = {
    "gmail.com",
    "pm.me",
    "proton.me",
    "protonmail.com",
    "outlook.com",
    "hotmail.com",
    "yahoo.com",
    "icloud.com",
    "hey.com",
}


def _read_local_dotenv() -> dict[str, str]:
    """Read local project .env (or ENV_FILE_PATH) directly, stripping any Windows UTF-8 BOM."""
    override_p = os.getenv("ENV_FILE_PATH", "").strip()
    target = Path(override_p) if override_p else (Path(__file__).resolve().parent / ".env")
    out: dict[str, str] = {}
    if target.is_file():
        for raw in target.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            line = raw.strip().lstrip("\ufeff")
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            ck = k.strip().lstrip("\ufeff")
            if ck:
                out[ck] = v.strip().strip('"').strip("'")
    return out


def _load_mail_creds() -> tuple[str, str, str, str, int] | None:
    """Return (display_name, address, password, imap_host, imap_port) or None if unconfigured."""
    vals: dict[str, str] = {}
    fallback_env = Path.home() / ".gemini" / "config" / "gmail.env"
    if fallback_env.is_file():
        for raw in fallback_env.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            line = raw.strip().lstrip("\ufeff")
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip().strip('"').strip("'")

    # Local project .env takes precedence over stale fallback files; process env overrides if non-empty
    local_env = _read_local_dotenv()
    vals.update({k: v for k, v in local_env.items() if v})

    def _get(key: str) -> str:
        return (os.getenv(key) or vals.get(key) or "").strip()

    display_name = _get("GMAIL_DISPLAY_NAME") or _get("MAIL_DISPLAY_NAME") or "Candidate"
    addr = _get("IMAP_USER") or _get("GMAIL_ADDRESS")
    raw_pw = _get("IMAP_PASSWORD") or _get("GMAIL_APP_PASSWORD")
    host = _get("IMAP_HOST") or "imap.gmail.com"
    port = int(_get("IMAP_PORT") or "993")
    pw = re.sub(r"\s+", "", raw_pw) if "gmail" in host.lower() else raw_pw.strip()
    if not addr or not pw:
        return None
    return display_name, addr, pw, host, port


def _load_gmail_creds() -> tuple[str, str, str]:
    creds = _load_mail_creds()
    if not creds:
        raise RuntimeError(
            "Email IMAP/Gmail credentials not configured. Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD (or IMAP_*) in .env, or use .eml draft export mode."
        )
    return creds[0], creds[1], creds[2]


def get_email_draft_mode() -> str:
    """Return active draft delivery backend: 'gmail', 'imap', or 'eml'."""
    local_env = _read_local_dotenv()
    explicit = (os.getenv("EMAIL_DRAFT_MODE") or local_env.get("EMAIL_DRAFT_MODE") or "").strip().lower()
    if explicit == "eml":
        return "eml"
    creds = _load_mail_creds()
    if not creds:
        return "eml"
    return "gmail" if "gmail" in creds[3].lower() else "imap"


def test_mail_connection(create_test_draft: bool = False) -> dict[str, Any]:
    """Verify configured Gmail/IMAP credentials and optionally save a harmless self-draft in Drafts."""
    creds = _load_mail_creds()
    if not creds:
        return {"ok": False, "error": "Gmail Address and Google App Password are required first."}
    disp, addr, pw, host, port = creds
    try:
        with imaplib.IMAP4_SSL(host, port, timeout=20) as imap:
            imap.login(addr, pw)
            default_drafts = os.getenv("IMAP_DRAFTS_FOLDER", "").strip() or ("[Gmail]/Drafts" if "gmail" in host.lower() else "Drafts")
            drafts_folder = _find_special_folder(imap, "\\Drafts", default_drafts)
            sel_st, _ = imap.select(_quote(drafts_folder), readonly=True)
            if sel_st != "OK":
                return {"ok": False, "error": f"Logged in, but Drafts folder {drafts_folder!r} could not be selected."}
            test_draft_created = False
            if create_test_draft:
                msg = EmailMessage()
                msg["From"] = email.utils.formataddr((disp, addr))
                msg["To"] = addr
                msg["Subject"] = "[Test Draft] Local Job Automation Studio Connected"
                msg["Date"] = email.utils.formatdate(localtime=True)
                msg.set_content(
                    "This harmless sample draft confirms Local Job Automation Studio can write directly into your Drafts folder via IMAP.\n\nNothing was sent. You can safely delete this draft.",
                    subtype="plain",
                    charset="utf-8",
                )
                st, resp = imap.append(_quote(drafts_folder), r"(\Draft)", None, msg.as_bytes())
                if st != "OK":
                    return {"ok": False, "error": f"Logged in, but IMAP APPEND to {drafts_folder!r} failed: {st} {resp}"}
                test_draft_created = True
            imap.logout()
        return {
            "ok": True,
            "address": addr,
            "host": host,
            "drafts_folder": drafts_folder,
            "test_draft_created": test_draft_created,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _find_special_folder(imap: imaplib.IMAP4_SSL, special_attr: str, fallback: str) -> str:
    typ, data = imap.list()
    if typ == "OK" and data:
        for item in data:
            if not isinstance(item, bytes):
                continue
            line = item.decode("utf-8", errors="replace")
            if special_attr.lower() in line.lower():
                m = re.search(r'"([^"]+)"\s*$', line)
                if m:
                    return m.group(1)
                parts = line.rsplit(" ", 1)
                if len(parts) == 2:
                    return parts[1].strip('"')
    return fallback


def _quote(mailbox: str) -> str:
    return mailbox if (mailbox.startswith('"') and mailbox.endswith('"')) else f'"{mailbox}"'


def save_gmail_draft(
    to: str,
    subject: str,
    body: str,
    already_contacted_path: str,
    attachments: list[str] | None = None,
    allow_followup: bool = False,
    in_reply_to: str = "",
) -> str:
    """Append a plain-text (plus optional attachments) email to [Gmail]/Drafts. NEVER sends."""
    to_clean = to.strip().lower()
    if "@" not in to_clean or "." not in to_clean.split("@")[-1]:
        return f"ERROR: Invalid recipient email address: {to!r}"

    already_file = Path(already_contacted_path)
    already: set[str] = set()
    if already_file.is_file():
        try:
            already = {e.strip().lower() for e in json.loads(already_file.read_text(encoding="utf-8"))}
        except Exception:
            already = set()

    if not allow_followup and to_clean in already:
        return f"SKIPPED: {to_clean} is already in already_contacted.json (duplicate prevented)."

    safe_subject = subject.replace("—", " - ").replace("–", " - ").strip()
    creds = _load_mail_creds() if get_email_draft_mode() != "eml" else None
    display_name = creds[0] if creds else (os.getenv("GMAIL_DISPLAY_NAME") or os.getenv("MAIL_DISPLAY_NAME") or "Candidate")
    user = creds[1] if creds else (os.getenv("GMAIL_ADDRESS") or "candidate@local.draft")

    msg = EmailMessage()
    msg["From"] = email.utils.formataddr((display_name, user))
    msg["To"] = to_clean
    msg["Subject"] = safe_subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body.strip(), subtype="plain", charset="utf-8")

    attached_names: list[str] = []
    for path_str in attachments or []:
        p = Path(path_str)
        if not p.is_file():
            continue
        ctype, encoding = mimetypes.guess_type(str(p))
        if ctype is None or encoding is not None:
            ctype = "application/octet-stream"
        maintype, subtype = ctype.split("/", 1)
        msg.add_attachment(p.read_bytes(), maintype=maintype, subtype=subtype, filename=p.name)
        attached_names.append(p.name)

    if not creds:
        # Zero-Config .eml Draft Export fallback (works for everyone without Gmail App Password!)
        eml_dir = already_file.parent / "drafts_eml"
        eml_dir.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^a-zA-Z0-9]+", "_", to_clean).strip("_")[:40]
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        eml_path = eml_dir / f"draft_{slug}_{ts}.eml"
        eml_path.write_bytes(msg.as_bytes())
        already.add(to_clean)
        already_file.parent.mkdir(parents=True, exist_ok=True)
        already_file.write_text(json.dumps(sorted(already), indent=2), encoding="utf-8")
        return f"DRAFTED as .eml file -> {eml_path} | To: {to_clean} | Subject: {safe_subject} | Attachments: {attached_names}"

    _, user, pwd, host, port = creds
    try:
        imap = imaplib.IMAP4_SSL(host, port, timeout=30)
        try:
            imap.login(user, pwd)
            default_drafts = os.getenv("IMAP_DRAFTS_FOLDER", "").strip() or ("[Gmail]/Drafts" if "gmail" in host.lower() else "Drafts")
            default_sent = os.getenv("IMAP_SENT_FOLDER", "").strip() or ("[Gmail]/Sent Mail" if "gmail" in host.lower() else "Sent")
            drafts_folder = _find_special_folder(imap, r"\Drafts", default_drafts)
            sent_folder = _find_special_folder(imap, r"\Sent", default_sent)

            if not allow_followup:
                dom = to_clean.split("@")[-1]
                query = to_clean if dom in PUBLIC_WEBMAIL_DOMAINS else dom
                for folder in (sent_folder, drafts_folder):
                    st, _ = imap.select(_quote(folder), readonly=True)
                    if st != "OK":
                        continue
                    st2, data = imap.search(None, "TO", f'"{query}"')
                    if st2 == "OK" and data and data[0].strip():
                        return f"SKIPPED: Already found existing email/draft matching {query!r} in {folder}."

            st, resp = imap.append(_quote(drafts_folder), r"(\Draft)", None, msg.as_bytes())
            if st != "OK":
                return f"ERROR: IMAP APPEND failed: {st} {resp}"
        finally:
            try:
                imap.logout()
            except Exception:
                pass
    except Exception as exc:
        # Save .eml backup if IMAP auth/network fails so no drafted outreach work is lost
        eml_dir = already_file.parent / "drafts_eml"
        eml_dir.mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^a-zA-Z0-9]+", "_", to_clean).strip("_")[:40]
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        eml_path = eml_dir / f"draft_{slug}_{ts}.eml"
        eml_path.write_bytes(msg.as_bytes())
        return f"ERROR: IMAP login/append failed ({exc}) — saved local .eml backup -> {eml_path}"

    already.add(to_clean)
    already_file.parent.mkdir(parents=True, exist_ok=True)
    already_file.write_text(json.dumps(sorted(already), indent=2), encoding="utf-8")
    return f"DRAFTED in {drafts_folder} -> To: {to_clean} | Subject: {safe_subject} | Attachments: {attached_names}"
