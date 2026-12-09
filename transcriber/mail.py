"""Email the transcript through Gmail (OAuth, gmail.send only) once the meeting has stopped.

The transcript is already complete on disk when this runs: a mail problem is reported with the command that sends
it later, never more. The Google libraries are imported only here, inside the functions, so a missing or broken
mail setup cannot stop a recording.

    .env: EMAIL_TO=someone@example.org        (several: comma-separated)
          GMAIL_CLIENT=...                     (optional) the OAuth client file, default <config>/credentials.json
          GMAIL_TOKEN=...                      (optional) where the sign-in is kept, default <config>/gmail-token.json
    <config> is ~/.config/meeting-transcriber (Windows: %APPDATA%\\meeting-transcriber), outside the repo.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import time
from email.message import EmailMessage
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/gmail.send"]
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
RETRY_DELAYS_S = (3, 10)            # after the first try: 3 tries in all
TIMEOUT_S = 30
MAX_BYTES = 10_000_000              # Gmail takes up to 25 MB; a transcript is ~50 kB an hour
INLINE_BYTES = 1_000_000            # larger transcripts are attached only
REPO = Path(__file__).resolve().parent.parent


class MailError(Exception):
    """Sending failed; the message says why in plain words."""


def cmd() -> str:
    """How the user starts the app (the launcher passes its own name), for the commands we suggest."""
    return os.environ.get("TRANSCRIBER_CMD") or "uv run transcribe"


def recipients() -> list[str]:
    """EMAIL_TO split on commas, semicolons or spaces. Raises MailError on something that is not an address."""
    raw = os.environ.get("EMAIL_TO", "")
    to = [a for a in re.split(r"[,;\s]+", raw) if a]
    bad = [a for a in to if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", a)]
    if bad:
        raise MailError(f"EMAIL_TO has something that is not an email address: {', '.join(bad)}")
    return to


def config_dir() -> Path:
    base = os.environ.get("APPDATA") if os.name == "nt" else None
    return Path(base or Path.home() / ".config") / "meeting-transcriber"


def _path(var: str, default: str) -> Path:
    v = os.environ.get(var, "").strip()
    if not v:
        return config_dir() / default
    p = Path(v).expanduser()
    if p.is_absolute():
        return p
    named = os.environ.get("TRANSCRIBER_ENV_FILE", "").strip()   # relative to the settings file it came from
    return (Path(named).expanduser().resolve().parent if named else REPO) / p


def paths() -> tuple[Path, Path]:
    """(OAuth client file, token file)."""
    return _path("GMAIL_CLIENT", "credentials.json"), _path("GMAIL_TOKEN", "gmail-token.json")


def problem() -> str | None:
    """Why sending at the end would fail, checked without the network; None when it should work."""
    if os.environ.get("TRANSCRIBER_TEST_MAILBOX"):
        return None
    if importlib.util.find_spec("google_auth_oauthlib") is None:
        return "the Google sign-in library is missing (run: uv sync)"
    _, token = paths()
    try:
        data = json.loads(token.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return f"Gmail is not set up yet (run once: {cmd()} --email-setup)"
    except (OSError, ValueError) as e:
        return f"cannot read the Gmail sign-in {token} ({e}); run {cmd()} --email-setup"
    if not isinstance(data, dict):
        return f"cannot read the Gmail sign-in {token}; run {cmd()} --email-setup"
    if not data.get("refresh_token") or not data.get("client_id") or not data.get("client_secret"):
        return f"the Gmail sign-in is incomplete; run {cmd()} --email-setup"
    scopes = data.get("scopes") or []
    if isinstance(scopes, str):
        scopes = scopes.split()
    if SCOPES[0] not in scopes:
        return f"the Gmail sign-in cannot send mail; run {cmd()} --email-setup"
    return None


def setup() -> Path:
    """Sign in once in the browser (gmail.send only) and keep the token. Returns the token path."""
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as e:
        raise MailError(f"the Google sign-in library is missing ({e}); run: uv sync") from e
    client, token = paths()
    if not client.is_file():
        raise MailError(f"no OAuth client file at {client}. Download a Desktop OAuth client from Google Cloud "
                        "(see README, Email) and put it there, or set GMAIL_CLIENT in .env.")
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")    # Google may add the account's earlier grants
    flow = InstalledAppFlow.from_client_secrets_file(str(client), SCOPES)
    try:
        creds = flow.run_local_server(port=0, open_browser=True, timeout_seconds=300,
                                      authorization_prompt_message="Sign in in your browser: {url}")
    except Exception as e:
        raise MailError(f"the Google sign-in did not finish ({e})") from e
    granted = getattr(creds, "granted_scopes", None) or creds.scopes or []
    if SCOPES[0] not in granted:            # a granular consent screen lets the user untick "send email"
        raise MailError("permission to send email was not given; run it again and allow \"Send email on your "
                        "behalf\"")
    _save(token, creds)
    return token


def _save(token: Path, creds) -> None:
    token.parent.mkdir(parents=True, exist_ok=True)
    tmp = token.with_name(token.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(creds.to_json())
    os.replace(tmp, token)


def _credentials():
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    if (p := problem()) is not None:
        raise MailError(p)
    _, token = paths()
    creds = Credentials.from_authorized_user_file(str(token))
    if not creds.valid:
        try:
            creds.refresh(Request())
        except RefreshError as e:           # revoked, expired (7 days for a "Testing" consent screen), wrong client
            raise MailError(f"the Gmail sign-in was refused ({e}); run {cmd()} --email-setup again") from e
        try:
            _save(token, creds)
        except OSError:
            pass                            # the fresh token still works for this send
    return creds


def incomplete_note(text: str) -> str:
    """The transcript's own end lines that say it may be incomplete, for the top of the email."""
    keep = ("Not complete:", "Audio kept for re-transcription")
    lines = text.splitlines()
    note = [line for line in lines if line.startswith(keep)]
    if not any(line.startswith("Ended: ") for line in lines):
        note.insert(0, "It has no end line: the recording was interrupted (a crash, or the terminal was closed).")
    return "\n".join(note)


def build(txt: Path, to: list[str], note: str | None = None) -> EmailMessage:
    """`note`: why the transcript may be incomplete ("" = it is complete); None = read it from the file's end lines."""
    data = txt.read_bytes()
    if len(data) > MAX_BYTES:
        raise MailError(f"{txt.name} is too large to email ({len(data) // 1_000_000} MB)")
    text = data.decode("utf-8", "replace")
    if note is None:
        note = incomplete_note(text)
    msg = EmailMessage()
    msg["To"] = ", ".join(to)
    msg["Subject"] = f"Meeting transcript: {txt.stem}" + (" (incomplete)" if note else "")
    parts = []
    if note:
        parts.append("THE TRANSCRIPT MAY BE INCOMPLETE:\n" + note + "\n")
    parts.append(f"The transcript is attached ({txt.name}).")
    if len(data) <= INLINE_BYTES:
        parts.append("\n" + text)
    msg.set_content("\n".join(parts), charset="utf-8")
    msg.add_attachment(data, maintype="text", subtype="plain", filename=txt.name, params={"charset": "utf-8"})
    return msg


def _never_connected(e: Exception) -> bool:
    """True when the message cannot have reached Gmail: the token refresh failed, or no connection was made."""
    import requests
    import urllib3
    from google.auth.exceptions import TransportError
    if isinstance(e, (TransportError, requests.ConnectTimeout)):
        return True
    reason = getattr(e.args[0] if e.args else None, "reason", None)     # requests wraps urllib3's MaxRetryError
    return isinstance(e, requests.ConnectionError) and isinstance(reason, urllib3.exceptions.NewConnectionError)


def send(txt: Path, to: list[str], note: str | None = None) -> None:
    """Email the transcript; raises MailError when it gives up. Retried only when the message cannot have reached
    Gmail (no connection made, "busy"): sending is not idempotent, and a duplicate is worse than a resend command."""
    if not to:
        raise MailError("no address: set EMAIL_TO in .env")
    msg = build(txt, to, note)
    box = os.environ.get("TRANSCRIBER_TEST_MAILBOX")          # tests: a folder instead of Gmail
    if box:
        if box == "fail":
            raise MailError("test failure")
        Path(box).mkdir(parents=True, exist_ok=True)
        (Path(box) / f"{txt.stem}.eml").write_bytes(bytes(msg))
        return
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import AuthorizedSession
    raw = base64.urlsafe_b64encode(bytes(msg)).decode("ascii")
    last = ""
    for delay in (0, *RETRY_DELAYS_S):
        if delay:
            time.sleep(delay)
        try:
            r = AuthorizedSession(_credentials()).post(SEND_URL, json={"raw": raw}, timeout=TIMEOUT_S)
        except MailError:
            raise
        except Exception as e:
            if not _never_connected(e):
                if isinstance(e, (RefreshError, ValueError)):          # revoked, or a token file that does not fit
                    raise MailError(f"the Gmail sign-in does not work ({e}); run {cmd()} --email-setup again") from e
                raise MailError(f"no answer from Gmail ({type(e).__name__}); it may have been sent, so check your "
                                "Sent folder before sending again") from e
            last = f"cannot reach Gmail ({type(e).__name__}: {e})"
            continue
        if r.status_code < 300:
            return
        if r.status_code in (429, 503):     # rate limit / unavailable: not taken
            last = f"Gmail is busy (HTTP {r.status_code})"
            continue
        if r.status_code >= 500:
            raise MailError(f"Gmail answered HTTP {r.status_code}; it may have been sent, so check your Sent folder "
                            "before sending again")
        hint = ""
        if r.status_code in (401, 403):
            hint = ("; the sign-in may lack gmail.send or the Gmail API is not enabled for the OAuth client's "
                    f"project (run {cmd()} --email-setup again)")
        raise MailError(f"Gmail refused the message (HTTP {r.status_code}: {r.text[:200].strip()}){hint}")
    raise MailError(last)
