import json
import logging
import os
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

from schemas import CandidateProfile

load_dotenv()

logger = logging.getLogger(__name__)

GOOGLE_SA_KEY = os.getenv("GOOGLE_SA_KEY", "./secrets/service-account.json")
SHEET_ID = os.getenv("SHEET_ID", "")
DRIVE_FOLDER_ID = os.getenv("DRIVE_FOLDER_ID", "")
CALENDAR_ID = os.getenv("CALENDAR_ID", "")
INTERVIEWER_NAME = os.getenv("INTERVIEWER_NAME", "")
INTERVIEWER_EMAIL = os.getenv("INTERVIEWER_EMAIL", "")
GOOGLE_IMPERSONATE_EMAIL = os.getenv("GOOGLE_IMPERSONATE_EMAIL", INTERVIEWER_EMAIL)
GOOGLE_OAUTH_CLIENT = os.getenv("GOOGLE_OAUTH_CLIENT", "./secrets/oauth-client.json")
GMAIL_TOKEN = os.getenv("GMAIL_TOKEN", "./secrets/gmail-token.json")
GMAIL_USER = os.getenv("GMAIL_USER", "me")
GMAIL_OAUTH_SCOPES = ["https://www.googleapis.com/auth/gmail.send"]
DRAFTS_DIR = os.getenv("DRAFTS_DIR", "./drafts")
TZ = ZoneInfo(os.getenv("TIMEZONE", "UTC"))
ALLOWED_SLOT_HOURS = (14,)
WEEKEND_WEEKDAYS = {3, 4}  # Thursday, Friday (Python: Monday=0 .. Sunday=6) — Iranian weekend

if not os.getenv("TIMEZONE"):
    logger.warning(
        "TIMEZONE is not set in .env — calendar slots use UTC. "
        "Set TIMEZONE to your Google Calendar timezone (e.g. Asia/Tehran, Europe/Amsterdam)."
    )
else:
    logger.info("Calendar timezone: %s", TZ)

SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/gmail.compose",
]

_services: dict[str, Any] = {}


def _credentials(for_gmail: bool = False):
    creds = service_account.Credentials.from_service_account_file(
        GOOGLE_SA_KEY, scopes=SCOPES
    )
    if for_gmail and os.getenv("GMAIL_USE_DELEGATION", "").lower() == "true":
        creds = creds.with_subject(GOOGLE_IMPERSONATE_EMAIL)
    return creds


def _service(name: str, version: str):
    key = f"{name}:{version}"
    if key not in _services:
        creds = _credentials(for_gmail=(name == "gmail"))
        _services[key] = build(name, version, credentials=creds, cache_discovery=False)
    return _services[key]


def download_from_drive(file_id: str, dest_dir: str = "./downloads") -> str:
    """Download a Drive file by id; return local path."""
    os.makedirs(dest_dir, exist_ok=True)
    drive = _service("drive", "v3")

    meta = drive.files().get(fileId=file_id, fields="name,mimeType").execute()
    filename = meta["name"]
    local_path = os.path.join(dest_dir, filename)

    request = drive.files().get_media(fileId=file_id)
    with open(local_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()

    logger.info("Downloaded Drive file %s -> %s", file_id, local_path)
    return local_path


def list_drive_folder_files(folder_id: str | None = None) -> list[dict]:
    """List non-folder files in the Drive folder."""
    folder_id = folder_id or DRIVE_FOLDER_ID
    drive = _service("drive", "v3")
    query = f"'{folder_id}' in parents and trashed=false and mimeType!='application/vnd.google-apps.folder'"
    result = drive.files().list(q=query, fields="files(id,name,mimeType,createdTime)").execute()
    return result.get("files", [])


SHEET_HEADERS = [
    "email",
    "name",
    "current_role",
    "years_experience",
    "skills",
    "status",
    "reason",
    "slot",
    "event_id",
    "processed_at",
]


def _ensure_sheet_headers() -> None:
    """Write the title row once if the sheet has no header yet."""
    sheets = _service("sheets", "v4")
    result = (
        sheets.spreadsheets()
        .values()
        .get(spreadsheetId=SHEET_ID, range="A1:J1")
        .execute()
    )
    first_row = result.get("values", [[]])[0] if result.get("values") else []
    if first_row == SHEET_HEADERS:
        return

    sheets.spreadsheets().values().update(
        spreadsheetId=SHEET_ID,
        range="A1:J1",
        valueInputOption="USER_ENTERED",
        body={"values": [SHEET_HEADERS]},
    ).execute()
    logger.info("Wrote sheet header row")


def append_candidate(
    profile: CandidateProfile,
    status: str,
    reason: str = "",
    slot: str = "",
    event_id: str = "",
) -> None:
    """Append a row to the Google Sheet."""
    _ensure_sheet_headers()
    sheets = _service("sheets", "v4")
    processed_at = datetime.now().isoformat(timespec="seconds")
    row = [
        profile.email,
        profile.name,
        profile.current_role,
        profile.years_experience,
        ", ".join(profile.skills),
        status,
        reason,
        slot,
        event_id,
        processed_at,
    ]
    sheets.spreadsheets().values().append(
        spreadsheetId=SHEET_ID,
        range="A:J",
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": [row]},
    ).execute()
    logger.info("Appended candidate %s to sheet with status=%s", profile.email, status)


def update_candidate_status(email: str, status: str) -> None:
    """Update status column for the most recent row matching email."""
    sheets = _service("sheets", "v4")
    result = (
        sheets.spreadsheets()
        .values()
        .get(spreadsheetId=SHEET_ID, range="A:J")
        .execute()
    )
    rows = result.get("values", [])
    for idx in range(len(rows) - 1, 0, -1):
        if rows[idx] and rows[idx][0].lower() == email.lower():
            row_num = idx + 1
            sheets.spreadsheets().values().update(
                spreadsheetId=SHEET_ID,
                range=f"F{row_num}",
                valueInputOption="USER_ENTERED",
                body={"values": [[status]]},
            ).execute()
            logger.info("Updated sheet status for %s -> %s", email, status)
            return
    logger.warning("No sheet row found for email %s", email)


def get_sheet_rows() -> list[list[str]]:
    sheets = _service("sheets", "v4")
    result = (
        sheets.spreadsheets()
        .values()
        .get(spreadsheetId=SHEET_ID, range="A:J")
        .execute()
    )
    return result.get("values", [])


def _next_weekday(start: date) -> date:
    d = start
    while d.weekday() in WEEKEND_WEEKDAYS:
        d += timedelta(days=1)
    return d


def _calendar_datetime(dt: datetime) -> str:
    """Google Calendar local time string (use with timeZone field, no UTC offset)."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def _slot_display(start_dt: datetime, end_dt: datetime) -> str:
    return f"{start_dt.strftime('%A %B %d, %Y %H:%M')}–{end_dt.strftime('%H:%M')} ({TZ})"


def _slot_candidates(day: date) -> list[tuple[datetime, datetime]]:
    """Single fixed 1-hour slot per workday: 14:00 local time."""
    return [
        (datetime.combine(day, time(14, 0), tzinfo=TZ), datetime.combine(day, time(15, 0), tzinfo=TZ)),
    ]


def _validate_slot(start_dt: datetime) -> None:
    if start_dt.hour not in ALLOWED_SLOT_HOURS or start_dt.minute != 0:
        raise ValueError(f"Invalid slot hour {start_dt.hour}:{start_dt.minute:02d} — only 14:00 allowed")


def _day_is_free(calendar, day: date) -> bool:
    """True if the candidate's calendar has no events at all on this day."""
    day_start = datetime.combine(day, time(0, 0), tzinfo=TZ)
    day_end = datetime.combine(day, time(23, 59, 59), tzinfo=TZ)
    body = {
        "timeMin": day_start.isoformat(),
        "timeMax": day_end.isoformat(),
        "items": [{"id": CALENDAR_ID}],
    }
    result = calendar.freebusy().query(body=body).execute()
    busy = result.get("calendars", {}).get(CALENDAR_ID, {}).get("busy", [])
    return not busy


def find_slots(max_days: int = 30) -> dict[str, str]:
    """
    Find the first workday (Saturday–Wednesday, skipping Thursday/Friday) whose
    calendar has no events at all, starting from tomorrow, and book it at 14:00
    local TIMEZONE for 1 hour. Days with any existing event are skipped entirely.
    """
    calendar = _service("calendar", "v3")
    day = _next_weekday(date.today() + timedelta(days=1))
    searched = 0

    while searched < max_days:
        if day.weekday() in WEEKEND_WEEKDAYS:
            day += timedelta(days=1)
            continue

        if _day_is_free(calendar, day):
            start_dt, end_dt = _slot_candidates(day)[0]
            _validate_slot(start_dt)
            slot = {
                "start": _calendar_datetime(start_dt),
                "end": _calendar_datetime(end_dt),
                "display": _slot_display(start_dt, end_dt),
                "timezone": str(TZ),
            }
            logger.info("Found free day, booking slot: %s", slot["display"])
            return slot

        day = _next_weekday(day + timedelta(days=1))
        searched += 1

    raise RuntimeError(f"No free day found within {max_days} workdays")


def create_event(profile: CandidateProfile, slot: dict[str, str]) -> str:
    """Create a Google Calendar interview event; return event id."""
    tz = slot.get("timezone", str(TZ))
    start_hour = int(slot["start"].split("T")[1].split(":")[0])
    if start_hour not in ALLOWED_SLOT_HOURS:
        raise ValueError(f"Refusing to create event at {slot['start']} — only 14:00 and 16:00 allowed")

    calendar = _service("calendar", "v3")
    event = {
        "summary": f"Interview: {profile.name}",
        "description": (
            f"Candidate: {profile.name}\n"
            f"Email: {profile.email}\n"
            f"Role: {profile.current_role}\n"
            f"Phone: {profile.phone}"
        ),
        "start": {"dateTime": slot["start"], "timeZone": tz},
        "end": {"dateTime": slot["end"], "timeZone": tz},
    }
    # Service accounts cannot add attendees without Google Workspace domain-wide delegation.
    if os.getenv("CALENDAR_USE_ATTENDEES", "").lower() == "true":
        event["attendees"] = [
            {"email": profile.email},
            {"email": INTERVIEWER_EMAIL, "displayName": INTERVIEWER_NAME},
        ]

    created = (
        calendar.events()
        .insert(calendarId=CALENDAR_ID, body=event, sendUpdates="none")
        .execute()
    )
    event_id = created["id"]
    logger.info("Created calendar event %s for %s", event_id, profile.name)
    return event_id


def save_email_draft_local(to: str, subject: str, body: str) -> str:
    """Save invite email as a local text file when Gmail API is unavailable."""
    import re

    os.makedirs(DRAFTS_DIR, exist_ok=True)
    safe = re.sub(r"[^\w.-]", "_", to.split("@")[0])
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(DRAFTS_DIR, f"{safe}_{stamp}.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"To: {to}\nSubject: {subject}\n\n{body}")
    logger.info("Saved local email draft: %s", path)
    return path


def _gmail_oauth_service():
    """Gmail API client authenticated as the user via OAuth (works on personal Gmail).

    Loads gmail-token.json, refreshes it if expired, or runs the installed-app
    browser flow once to create it. Sending uses the user's own account, so the
    message lands in their real Sent folder.
    """
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = None
    if os.path.exists(GMAIL_TOKEN):
        creds = Credentials.from_authorized_user_file(GMAIL_TOKEN, GMAIL_OAUTH_SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(
                GOOGLE_OAUTH_CLIENT, GMAIL_OAUTH_SCOPES
            )
            creds = flow.run_local_server(port=0)
        os.makedirs(os.path.dirname(GMAIL_TOKEN) or ".", exist_ok=True)
        with open(GMAIL_TOKEN, "w", encoding="utf-8") as fh:
            fh.write(creds.to_json())

    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def send_email(to: str, subject: str, body: str) -> str:
    """Send the invite email from the user's Gmail account via OAuth.

    Falls back to saving a local draft file if sending fails, so the pipeline
    never crashes on email problems.
    """
    import base64
    from email.mime.text import MIMEText

    try:
        gmail = _gmail_oauth_service()
        message = MIMEText(body)
        message["to"] = to
        message["from"] = INTERVIEWER_EMAIL
        message["subject"] = subject
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        sent = (
            gmail.users()
            .messages()
            .send(userId=GMAIL_USER, body={"raw": raw})
            .execute()
        )
        message_id = sent["id"]
        logger.info("Sent email %s to %s", message_id, to)
        return message_id
    except Exception as exc:
        logger.warning(
            "Gmail send failed (%s). Saving local draft instead. "
            "Check that %s exists, the OAuth consent screen includes the "
            "gmail.send scope, and %s is an authorized test user.",
            exc,
            GOOGLE_OAUTH_CLIENT,
            INTERVIEWER_EMAIL,
        )
        return save_email_draft_local(to, subject, body)


def create_gmail_draft(to: str, subject: str, body: str) -> str:
    """Save a Gmail draft, or a local file fallback on personal Gmail / SA limits."""
    import base64
    from email.mime.text import MIMEText

    try:
        gmail = _service("gmail", "v1")
        message = MIMEText(body)
        message["to"] = to
        message["from"] = INTERVIEWER_EMAIL
        message["subject"] = subject
        raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
        draft = gmail.users().drafts().create(
            userId="me",
            body={"message": {"raw": raw}},
        ).execute()
        draft_id = draft["id"]
        logger.info("Created Gmail draft %s for %s", draft_id, to)
        return draft_id
    except Exception as exc:
        logger.warning(
            "Gmail draft API unavailable (%s). Saving local draft instead. "
            "For Gmail drafts on Google Workspace, set GMAIL_USE_DELEGATION=true "
            "and configure domain-wide delegation for the service account.",
            exc,
        )
        return save_email_draft_local(to, subject, body)
