"""Google Sheets sync for Daily Tracker (gspread + google-auth, service account).

Each person creates a Google Sheet in their own Drive and shares it (Editor) with the
service account's email. The tracker writes to a tab named "Daily Tracker":

    date       | Drink water | Mood    | Exercise | Exercise › Kind › Run | ...
    2026-12-10 | 1           | Good    | 1        | 1                     |

One column per answerable part of each prompt: yes/no parts are 1 = yes, 0 = no,
blank = skip or not asked; pick-one parts hold the choice (plus a number column if the
choices have numbers); pick-any options and checklist lines get one 1/0 column each.

Charts: the first sync to a sheet also adds a "Charts" tab with two charts, fed by a
"Chart data" tab that the tracker rewrites whenever something changes:
  1. a line chart with one series per goal: % of the last 7 tracked days it was done;
  2. a column chart of days when every goal was met (1) or not (0).
"All goals met" only counts goals that were being tracked on that day, so adding a goal
later never turns an earlier perfect day into a miss.

"Unsent" data = every date whose answers differ from what was last sent. New dates are
appended; dates already in the sheet (e.g. a skip that later became a yes) are updated
in place, touching only the goal cells, so extra columns or formulas you add are kept.
"""
import copy
import hashlib
import json
import os
import re
import threading
from datetime import date, timedelta

import core
from core import active, column_names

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
CHARTS_TAB = "Charts"
DATA_TAB = "Chart data"
WINDOW = 7  # days in the rolling completion rate
LINE_TITLE = "Goals: % done over the last 7 days"
BAR_TITLE = "Days with all goals met"
PALETTE = ["#e2718f", "#3fae85", "#8c74e8", "#d4a72c", "#4aa3df", "#f08a4b",
           "#b05fc4", "#5c9e3a", "#d1495b", "#2a9d8f", "#7a6ff0", "#c9852b"]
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


def _norm(items):
    """Accept prompts in any stored version (earlier goals had no question tree)."""
    return [core.normalize_item(copy.deepcopy(i)) for i in items]


def all_columns(items):
    """[(column id, header name, kind)] for every prompt, in prompt order."""
    out = []
    for it in _norm(items):
        out.extend(core.item_columns(it))
    return out


def sheet_rows(items, entries, numeric=True):
    """{date: {column id: value}} for every saved day."""
    by_id = {i["id"]: i for i in _norm(items)}
    rows = {}
    for d, day in core.normalize_entries(entries).items():
        row = {}
        for iid, ans in day.items():
            if iid in by_id:
                row.update(core.item_cells(by_id[iid], ans, numeric))
        if row:
            rows[d] = row
    return rows


def unsent_dates(rows, state):
    sent = state.get("sent", {})
    return sorted(d for d, row in rows.items() if row != sent.get(d))


def sync_worksheet(ws, items, entries, state):
    """Push unsent days to an open worksheet. Mutates `state`. Returns (appended, updated).

    state = {"sent": {date: {column id: value}}, "cols": {column id: header name last written}}
    Columns are matched by id, so renamed prompts and options keep their column.
    """
    cols = state.setdefault("cols", {})
    sent = state.setdefault("sent", {})
    columns = all_columns(items)
    rows = sheet_rows(items, entries)

    # ---- header ----
    header = list(ws.row_values(1) or [])
    dirty = False
    if not header:
        header, dirty = ["date"], True
    idx = {}  # column id -> 0-based column index
    for (cid, _, _), name in zip(columns, core.unique_names([c[1] for c in columns])):
        j = None
        old = cols.get(cid)
        if old in header[1:]:
            j = header.index(old, 1)
        elif name in header[1:] and header.index(name, 1) not in idx.values():
            j = header.index(name, 1)
        if j is None:
            header.append(name)
            j = len(header) - 1
            dirty = True
        elif header[j] != name:
            header[j] = name  # renamed
            dirty = True
        idx[cid] = j
        cols[cid] = name
    if dirty:
        if ws.col_count < len(header):
            ws.add_cols(len(header) - ws.col_count)
        ws.update([header], range_name="A1", value_input_option="USER_ENTERED")

    todo = unsent_dates(rows, state)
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
        row = rows[d]
        before = sent.get(d) or {}
        if d in row_of:
            r = row_of[d]
            for cid, j in idx.items():
                if cid in row or cid in before:  # only our cells; your own columns stay
                    updates.append({"range": a1(r, j + 1), "values": [[row.get(cid, "")]]})
        else:
            line = [""] * len(header)
            line[0] = d
            for cid, v in row.items():
                if cid in idx:
                    line[idx[cid]] = v
            new_rows.append(line)

    if updates:
        ws.batch_update(updates, value_input_option="USER_ENTERED")
    if new_rows:
        ws.append_rows(new_rows, value_input_option="USER_ENTERED", table_range="A1")
    for d in todo:
        sent[d] = dict(rows[d])
    return len(new_rows), sum(1 for d in todo if d in row_of)


# ---------- charts ----------
def goal_items(items):
    """Prompts charted as goals: the ones whose main question is yes/no."""
    return [it for it in items if it.get("node", {}).get("type", "yesno") == "yesno"]


def _root(day, it):
    ans = day.get(it["id"]) if day else None
    if isinstance(ans, dict):
        return ans.get(it["id"])
    return ans


def all_met(items, day, d):
    """1 if every goal counted on date d was answered yes, 0 if not, '' if none was tracked.

    Only prompts marked "counts toward all goals met" and tracked on that day are used,
    so adding a prompt later never changes an earlier day."""
    tracked = [it for it in goal_items(items) if it.get("counts", True) and active(it, d)]
    if not tracked:
        return ""
    return 1 if all(_root(day, it) == "yes" for it in tracked) else 0


def chart_table(items, entries):
    """Rows for the 'Chart data' tab: date, all-goals-met, then one 7-day % column per goal.

    Every calendar day from the first to the last saved day gets a row, so the time axis
    has no jumps. Days that were never saved have a blank 'all goals met'.
    """
    goals = goal_items(items)
    header = ["date", "All goals met"] + column_names(goals)
    if not entries:
        return [header]
    first, last = date.fromisoformat(min(entries)), date.fromisoformat(max(entries))
    rows = [header]
    d = first
    while d <= last:
        ds = d.isoformat()
        day = entries.get(ds)
        row = [ds, all_met(items, day, ds) if day is not None else ""]
        for it in goals:
            done = []
            for k in range(WINDOW):
                dk = (d - timedelta(days=k)).isoformat()
                e = entries.get(dk)
                if e is not None and active(it, dk):
                    done.append(1 if _root(e, it) == "yes" else 0)
            row.append(round(100 * sum(done) / len(done)) if done else "")
        rows.append(row)
        d += timedelta(days=1)
    return rows


def _rgb(hex_color):
    h = hex_color.lstrip("#")
    return {"rgbColor": {"red": int(h[0:2], 16) / 255, "green": int(h[2:4], 16) / 255,
                         "blue": int(h[4:6], 16) / 255}}


def _col(sheet_id, col):
    # No endRowIndex: the chart grows automatically as days are added.
    return {"sourceRange": {"sources": [{"sheetId": sheet_id, "startRowIndex": 0,
                                         "startColumnIndex": col, "endColumnIndex": col + 1}]}}


def line_spec(data_id, n_goals):
    return {
        "title": LINE_TITLE,
        "basicChart": {
            "chartType": "LINE",
            "legendPosition": "BOTTOM_LEGEND",
            "headerCount": 1,
            "lineSmoothing": True,
            "axis": [
                {"position": "BOTTOM_AXIS", "title": "Date"},
                {"position": "LEFT_AXIS", "title": "% of tracked days done",
                 "viewWindowOptions": {"viewWindowMode": "EXPLICIT", "viewWindowMin": 0, "viewWindowMax": 100}},
            ],
            "domains": [{"domain": _col(data_id, 0)}],
            "series": [{"series": _col(data_id, 2 + k), "targetAxis": "LEFT_AXIS",
                        "colorStyle": _rgb(PALETTE[k % len(PALETTE)])} for k in range(n_goals)],
        },
    }


def bar_spec(data_id):
    return {
        "title": BAR_TITLE,
        "basicChart": {
            "chartType": "COLUMN",
            "legendPosition": "NO_LEGEND",
            "headerCount": 1,
            "axis": [
                {"position": "BOTTOM_AXIS", "title": "Date"},
                {"position": "LEFT_AXIS", "title": "All goals met (1 = yes)",
                 "viewWindowOptions": {"viewWindowMode": "EXPLICIT", "viewWindowMin": 0, "viewWindowMax": 1}},
            ],
            "domains": [{"domain": _col(data_id, 0)}],
            "series": [{"series": _col(data_id, 1), "targetAxis": "LEFT_AXIS", "colorStyle": _rgb("#3fae85")}],
        },
    }


def _tab(sh, title, rows=100, cols=10):
    """Open a tab by title, creating it if missing."""
    for ws in sh.worksheets():
        if ws.title == title:
            return ws
    return sh.add_worksheet(title=title, rows=rows, cols=cols)


def _add_chart(spec, sheet_id, row, height):
    return {"addChart": {"chart": {"spec": spec, "position": {"overlayPosition": {
        "anchorCell": {"sheetId": sheet_id, "rowIndex": row, "columnIndex": 0},
        "offsetXPixels": 12, "offsetYPixels": 12, "widthPixels": 860, "heightPixels": height}}}}}


def _find_charts(sh, sheet_id=None):
    """{title: chartId} for charts on one tab (or on any tab if sheet_id is None)."""
    found = {}
    for tab in sh.fetch_sheet_metadata().get("sheets", []):
        if sheet_id is not None and tab["properties"]["sheetId"] != sheet_id:
            continue
        for c in tab.get("charts", []):
            found[c.get("spec", {}).get("title", "")] = c["chartId"]
    return found


def sync_charts(sh, items, entries, state):
    """Keep the 'Chart data' tab current and make sure the two charts exist. Mutates `state`.

    Returns a short note for the status line ('' when nothing new to report).
    """
    n = len(goal_items(items))
    if not n:
        return ""  # a line chart needs at least one series
    table = chart_table(items, entries)
    digest = hashlib.sha1(json.dumps(table).encode()).hexdigest()
    charts = state.get("charts")
    if charts and charts.get("n") == n and state.get("chart_hash") == digest:
        return ""  # nothing changed: no API calls

    data_ws = _tab(sh, DATA_TAB)
    if state.get("chart_hash") != digest:
        data_ws.resize(rows=max(len(table) + 50, 100), cols=max(len(table[0]) + 2, 10))
        data_ws.clear()
        data_ws.update(table, range_name="A1", value_input_option="USER_ENTERED")
        state["chart_hash"] = digest

    if not charts:
        charts_ws = _tab(sh, CHARTS_TAB, rows=60, cols=12)
        existing = _find_charts(sh, charts_ws.id)  # reuse if this sheet was linked before
        reqs = []
        if LINE_TITLE in existing:
            reqs.append({"updateChartSpec": {"chartId": existing[LINE_TITLE], "spec": line_spec(data_ws.id, n)}})
        else:
            reqs.append(_add_chart(line_spec(data_ws.id, n), charts_ws.id, row=0, height=420))
        if BAR_TITLE not in existing:
            reqs.append(_add_chart(bar_spec(data_ws.id), charts_ws.id, row=22, height=300))
        resp = sh.batch_update({"requests": reqs})
        for r in resp.get("replies", []):
            if r and "addChart" in r:
                c = r["addChart"]["chart"]
                existing[c["spec"]["title"]] = c["chartId"]
        state["charts"] = {"line": existing[LINE_TITLE], "bar": existing[BAR_TITLE], "n": n}
        return "Charts added."

    if charts.get("n") != n:
        # A goal was added: one line-chart series per goal. If the person deleted the
        # chart on purpose, leave it deleted.
        if charts["line"] in _find_charts(sh).values():
            sh.batch_update({"requests": [{"updateChartSpec": {"chartId": charts["line"],
                                                               "spec": line_spec(data_ws.id, n)}}]})
        charts["n"] = n
    return ""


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
