"""Google Sheets sync for Daily Tracker (gspread + google-auth, service account).

Each person creates a Google Sheet in their own Drive and shares it (Editor) with the
service account's email. The tracker writes to a tab named "Daily Tracker":

    date       | Drink water | Read 10 pages | ...
    2026-12-10 | 1           | 0             |

1 = yes, 0 = no, blank = skip / not tracked.

"Unsent" data = every date whose answers differ from what was last sent. New dates are
appended; dates already in the sheet (e.g. a skip that later became a yes) are updated
in place, touching only the goal cells, so extra columns or formulas you add are kept.
"""
import json
import os
import re
import threading
from datetime import date, timedelta

try:
    import gspread
    from google.oauth2.service_account import Credentials
    HAVE_LIBS = True
except ImportError:  # sync is optional; the tracker runs without these packages
    gspread = None
    Credentials = None
    HAVE_LIBS = False

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
WORKSHEET = "Daily Tracker"
VALUE = {"yes": 1, "no": 0, "skip": ""}
_KEY_IN_URL = re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]{20,})")
_BARE_KEY = re.compile(r"^[a-zA-Z0-9_-]{20,}$")
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_key(text):
    """Accept a full Google Sheets URL or a bare spreadsheet key."""
    s = (text or "").strip()
    m = _KEY_IN_URL.search(s)
    if m:
        return m.group(1)
    if _BARE_KEY.match(s):
        return s
    raise ValueError("That doesn't look like a Google Sheets link.")


def sheet_url(key):
    return f"https://docs.google.com/spreadsheets/d/{key}/edit"


def a1(row, col):
    """1-based row/col -> A1 notation."""
    letters = ""
    while col:
        col, rem = divmod(col - 1, 26)
        letters = chr(65 + rem) + letters
    return f"{letters}{row}"


def to_iso(v):
    """Column-A cell (unformatted) -> 'YYYY-MM-DD' or None. Dates come back as serial numbers."""
    if isinstance(v, (int, float)) and not isinstance(v, bool) and 20000 < v < 80000:
        return (date(1899, 12, 30) + timedelta(days=int(v))).isoformat()
    if isinstance(v, str) and _ISO.match(v.strip()):
        return v.strip()
    return None


def column_names(items):
    """Unique header names in item order (two goals may share a name)."""
    seen, out = {}, []
    for it in items:
        n = it["name"]
        seen[n] = seen.get(n, 0) + 1
        out.append(n if seen[n] == 1 else f"{n} ({seen[n]})")
    return out


def unsent_dates(entries, state):
    sent = state.get("sent", {})
    return sorted(d for d, day in entries.items() if day and day != sent.get(d))


def sync_worksheet(ws, items, entries, state):
    """Push unsent days to an open worksheet. Mutates `state`. Returns (appended, updated).

    state = {"sent": {date: {item_id: answer}}, "cols": {item_id: header name last written}}
    """
    cols = state.setdefault("cols", {})
    sent = state.setdefault("sent", {})

    # ---- header: one column per goal, matched by id (survives renames) ----
    header = list(ws.row_values(1) or [])
    dirty = False
    if not header:
        header, dirty = ["date"], True
    idx = {}  # item_id -> 0-based column index
    for it, name in zip(items, column_names(items)):
        j = None
        old = cols.get(it["id"])
        if old in header[1:]:
            j = header.index(old, 1)
        elif name in header[1:] and header.index(name, 1) not in idx.values():
            j = header.index(name, 1)
        if j is None:
            header.append(name)
            j = len(header) - 1
            dirty = True
        elif header[j] != name:
            header[j] = name  # goal was renamed
            dirty = True
        idx[it["id"]] = j
        cols[it["id"]] = name
    if dirty:
        if ws.col_count < len(header):
            ws.add_cols(len(header) - ws.col_count)
        ws.update([header], range_name="A1", value_input_option="USER_ENTERED")

    todo = unsent_dates(entries, state)
    if not todo:
        return 0, 0

    # ---- find rows already in the sheet, keyed by date in column A ----
    col_a = ws.col_values(1, value_render_option="UNFORMATTED_VALUE")
    row_of = {}
    for r, v in enumerate(col_a[1:], start=2):
        d = to_iso(v)
        if d and d not in row_of:
            row_of[d] = r

    updates, new_rows = [], []
    for d in todo:
        day = entries[d]
        if d in row_of:
            r = row_of[d]
            for iid, j in idx.items():
                if iid in day or iid in sent.get(d, {}):
                    updates.append({"range": a1(r, j + 1), "values": [[VALUE.get(day.get(iid), "")]]})
        else:
            row = [""] * len(header)
            row[0] = d
            for iid, a in day.items():
                if iid in idx:
                    row[idx[iid]] = VALUE.get(a, "")
            new_rows.append(row)

    if updates:
        ws.batch_update(updates, value_input_option="USER_ENTERED")
    if new_rows:
        ws.append_rows(new_rows, value_input_option="USER_ENTERED", table_range="A1")
    for d in todo:
        sent[d] = dict(entries[d])
    return len(new_rows), sum(1 for d in todo if d in row_of)


class Sheets:
    """Holds the service-account client. Safe to construct when libs/credentials are missing."""

    def __init__(self, cred_path):
        self.cred_path = cred_path
        self.email = None
        self.reason = None
        self._client = None
        self._lock = threading.Lock()
        if not HAVE_LIBS:
            self.reason = "gspread / google-auth not installed (pip install -r requirements.txt)"
        elif not cred_path or not os.path.exists(cred_path):
            self.reason = f"service account key not found at {cred_path}"
        else:
            try:
                with open(cred_path, encoding="utf-8") as f:
                    self.email = json.load(f)["client_email"]
            except Exception as e:  # noqa: BLE001
                self.reason = f"could not read service account key: {e}"

    @property
    def available(self):
        return self.reason is None

    def client(self):
        with self._lock:
            if self._client is None:
                creds = Credentials.from_service_account_file(self.cred_path, scopes=SCOPES)
                self._client = gspread.authorize(creds)
            return self._client

    def worksheet(self, key):
        """Open the spreadsheet and the 'Daily Tracker' tab, creating the tab if needed."""
        sh = self.client().open_by_key(key)
        try:
            ws = sh.worksheet(WORKSHEET)
        except gspread.exceptions.WorksheetNotFound:
            ws = sh.add_worksheet(title=WORKSHEET, rows=1000, cols=26)
            try:
                ws.freeze(rows=1)
                ws.format("1:1", {"textFormat": {"bold": True}})
            except Exception:  # noqa: BLE001 - cosmetic only
                pass
        return sh, ws

    def friendly(self, e):
        """Turn gspread/google errors into a message a person can act on."""
        status = getattr(getattr(e, "response", None), "status_code", None)
        if HAVE_LIBS and isinstance(e, gspread.exceptions.SpreadsheetNotFound) or status == 404:
            return f"Sheet not found, or not shared with {self.email}."
        if status == 403 or isinstance(e, PermissionError):  # gspread raises bare PermissionError on 403
            return f"No access. Share the sheet with {self.email} as Editor."
        if status == 429:
            return "Google is rate-limiting; try again in a minute."
        offline = (OSError, TimeoutError)
        if HAVE_LIBS:
            from google.auth.exceptions import TransportError
            offline += (TransportError,)
        if isinstance(e, offline) and status is None:
            return "Couldn't reach Google. Is the server online?"
        return f"Sync failed: {e}"
