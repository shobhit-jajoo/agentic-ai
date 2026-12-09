"""Gmail API client (your personal account, OAuth installed-app flow).

Scopes are the minimum needed: send mail and read threads for reply detection.
The OAuth client secret and token live in SECRETS_DIR (default ~/.outreach-agent), outside the repo.
Run once on your laptop:  uv run python -m app.cli gmail-auth
"""

import base64
import mimetypes
import logging
import os
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr

from app.config import get_settings

log = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
]


class GmailNotConfigured(RuntimeError):
    pass


def run_oauth_flow() -> str:
    """Interactive: opens a browser, stores the token with owner-only permissions."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    s = get_settings()
    if not s.gmail_client_secret_path.exists():
        raise GmailNotConfigured(
            f"Put your OAuth client JSON (Desktop app) at {s.gmail_client_secret_path}"
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(s.gmail_client_secret_path), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True)
    s.secrets_dir.mkdir(parents=True, exist_ok=True)
    s.gmail_token_path.write_text(creds.to_json(), encoding="utf-8")
    try:
        os.chmod(s.gmail_token_path, 0o600)
    except OSError:
        pass
    return str(s.gmail_token_path)


def _body_text(payload: dict) -> str:
    """Return the text/plain body of a Gmail API message payload (recursive)."""
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")
    for part in payload.get("parts", []) or []:
        t = _body_text(part)
        if t:
            return t
    if payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")
    return ""


def _headers(payload: dict) -> dict:
    return {h["name"].lower(): h["value"] for h in payload.get("headers", [])}


class GmailClient:
    def __init__(self):
        self._service = None
        self._me = None

    @property
    def service(self):
        if self._service is None:
            from google.auth.transport.requests import Request
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build

            s = get_settings()
            if not s.gmail_token_path.exists():
                raise GmailNotConfigured("Gmail not connected: run `uv run python -m app.cli gmail-auth`")
            creds = Credentials.from_authorized_user_file(str(s.gmail_token_path), SCOPES)
            if not creds.valid:
                if creds.expired and creds.refresh_token:
                    creds.refresh(Request())  # in memory only; token file is mounted read-only
                else:
                    raise GmailNotConfigured("Gmail token invalid: re-run gmail-auth")
            self._service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return self._service

    def my_email(self) -> str:
        if self._me is None:
            self._me = self.service.users().getProfile(userId="me").execute()["emailAddress"].lower()
        return self._me

    def send(self, *, to: str, subject: str, body: str, thread_id: str | None = None,
             in_reply_to: str | None = None, attachment: tuple[str, bytes] | None = None,
             html: str | None = None) -> dict:
        s = get_settings()
        msg = EmailMessage()
        sender = s.gmail_sender or self.my_email()
        msg["From"] = formataddr((s.sender_name, sender)) if s.sender_name else sender
        msg["To"] = to
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
        if in_reply_to:
            msg["In-Reply-To"] = in_reply_to
            msg["References"] = in_reply_to
        msg.set_content(body)
        if html:  # same text; email apps that show HTML get link buttons, the rest get the plain text
            msg.add_alternative(html, subtype="html")
        if attachment:
            name, data = attachment
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            maintype, subtype = ctype.split("/", 1)
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
        payload = {"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}
        if thread_id:
            payload["threadId"] = thread_id
        res = self.service.users().messages().send(userId="me", body=payload).execute()
        return {"id": res["id"], "threadId": res["threadId"], "rfc_message_id": msg["Message-ID"]}

    def get_message(self, msg_id: str) -> dict:
        m = self.service.users().messages().get(userId="me", id=msg_id, format="full").execute()
        return self._simplify(m)

    def get_thread(self, thread_id: str) -> list[dict]:
        t = self.service.users().threads().get(userId="me", id=thread_id, format="full").execute()
        return [self._simplify(m) for m in t.get("messages", [])]

    def search(self, query: str, max_results: int = 50) -> list[str]:
        res = self.service.users().messages().list(userId="me", q=query, maxResults=max_results).execute()
        return [m["id"] for m in res.get("messages", [])]

    @staticmethod
    def _simplify(m: dict) -> dict:
        h = _headers(m.get("payload", {}))
        return {
            "id": m["id"],
            "threadId": m.get("threadId"),
            "from": parseaddr(h.get("from", ""))[1].lower(),
            "subject": h.get("subject", ""),
            "internal_date_ms": int(m.get("internalDate", 0)),
            "snippet": m.get("snippet", ""),
            "body": _body_text(m.get("payload", {}))[:20000],
            "labels": m.get("labelIds", []),
        }


_gmail = None


def get_gmail():
    global _gmail
    if _gmail is None:
        _gmail = GmailClient()
    return _gmail


def set_gmail(client) -> None:
    global _gmail
    _gmail = client


def gmail_status() -> dict:
    s = get_settings()
    status = {
        "client_secret_present": s.gmail_client_secret_path.exists(),
        "token_present": s.gmail_token_path.exists(),
        "secrets_dir": str(s.secrets_dir),
        "connected_as": None,
        "error": None,
    }
    if status["token_present"]:
        try:
            status["connected_as"] = get_gmail().my_email()
        except Exception as e:  # surface, don't crash the dashboard
            status["error"] = str(e)[:300]
    return status
