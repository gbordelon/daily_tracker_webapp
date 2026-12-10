"""Offline tests for the Google Sheets sync logic, using an in-memory fake worksheet.

Run: python3 -m unittest discover -s tests
"""
import os
import re
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sheets  # noqa: E402

ISO = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_a1(a1):
    m = re.match(r"^([A-Z]+)(\d+)$", a1)
    col = 0
    for ch in m.group(1):
        col = col * 26 + ord(ch) - 64
    return int(m.group(2)), col


class FakeWorksheet:
    """Implements the slice of gspread.Worksheet that sheets.sync_worksheet uses."""

    def __init__(self, cols=26):
        self.grid = []
        self.col_count = cols
        self.calls = []

    def _set(self, r, c, v, mode):
        if c > self.col_count:
            raise ValueError("exceeds grid limits")
        if mode == "USER_ENTERED" and isinstance(v, str) and ISO.match(v):
            v = (date.fromisoformat(v) - date(1899, 12, 30)).days  # Sheets stores dates as serials
        while len(self.grid) < r:
            self.grid.append([])
        row = self.grid[r - 1]
        while len(row) < c:
            row.append("")
        row[c - 1] = v

    def row_values(self, r):
        row = self.grid[r - 1] if r <= len(self.grid) else []
        out = [("" if v is None else v) for v in row]
        while out and out[-1] == "":
            out.pop()
        return [str(v) if not isinstance(v, str) else v for v in out]

    def col_values(self, c, value_render_option=None):
        out = [(row[c - 1] if len(row) >= c else "") for row in self.grid]
        while out and out[-1] == "":
            out.pop()
        return out

    def add_cols(self, n):
        self.col_count += n

    def update(self, values, range_name=None, value_input_option=None):
        self.calls.append("update")
        r0, c0 = parse_a1(range_name)
        for i, row in enumerate(values):
            for j, v in enumerate(row):
                self._set(r0 + i, c0 + j, v, value_input_option)

    def batch_update(self, data, value_input_option=None):
        self.calls.append("batch_update")
        for d in data:
            self.update(d["values"], d["range"], value_input_option)

    def append_rows(self, values, value_input_option=None, table_range=None):
        self.calls.append("append_rows")
        last = max((i + 1 for i, row in enumerate(self.grid) if any(v != "" for v in row)), default=0)
        for i, row in enumerate(values):
            for j, v in enumerate(row):
                self._set(last + 1 + i, j + 1, v, value_input_option)

    def table(self):
        """Grid with serials converted back to ISO strings, for readable asserts."""
        return [[sheets.to_iso(v) or v for v in row] for row in self.grid]


ITEMS = [{"id": "a1", "name": "Water"}, {"id": "b2", "name": "Read"}]


class SyncTests(unittest.TestCase):
    def test_parse_key(self):
        k = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abc"
        self.assertEqual(sheets.parse_key(f"https://docs.google.com/spreadsheets/d/{k}/edit#gid=0"), k)
        self.assertEqual(sheets.parse_key(k), k)
        with self.assertRaises(ValueError):
            sheets.parse_key("https://example.com/nope")

    def test_first_sync_writes_header_and_rows(self):
        ws, state = FakeWorksheet(), {}
        entries = {"2026-12-09": {"a1": "yes", "b2": "no"}, "2026-12-10": {"a1": "skip", "b2": "yes"}}
        self.assertEqual(sheets.sync_worksheet(ws, ITEMS, entries, state), (2, 0))
        self.assertEqual(ws.table(), [["date", "Water", "Read"],
                                      ["2026-12-09", 1, 0],
                                      ["2026-12-10", "", 1]])

    def test_only_unsent_and_changed_days_are_sent(self):
        ws, state = FakeWorksheet(), {}
        entries = {"2026-12-09": {"a1": "yes", "b2": "no"}, "2026-12-10": {"a1": "skip"}}
        sheets.sync_worksheet(ws, ITEMS, entries, state)
        ws.calls.clear()
        self.assertEqual(sheets.sync_worksheet(ws, ITEMS, entries, state), (0, 0))
        self.assertEqual(ws.calls, [])  # nothing to do, no API writes

        entries["2026-12-10"] = {"a1": "yes", "b2": "yes"}  # skip became yes later that day
        entries["2026-12-11"] = {"a1": "no", "b2": "no"}
        self.assertEqual(sheets.sync_worksheet(ws, ITEMS, entries, state), (1, 1))
        self.assertEqual(ws.table()[2], ["2026-12-10", 1, 1])
        self.assertEqual(ws.table()[3], ["2026-12-11", 0, 0])
        self.assertEqual(len(ws.table()), 4)  # updated in place, not duplicated

    def test_new_goal_adds_column_rename_updates_header(self):
        ws, state = FakeWorksheet(cols=3), {}
        sheets.sync_worksheet(ws, ITEMS, {"2026-12-09": {"a1": "yes"}}, state)
        items = [{"id": "a1", "name": "Drink water"}, ITEMS[1], {"id": "c3", "name": "Stretch"}]
        sheets.sync_worksheet(ws, items, {"2026-12-09": {"a1": "yes"}, "2026-12-10": {"c3": "yes"}}, state)
        self.assertEqual(ws.table()[0], ["date", "Drink water", "Read", "Stretch"])
        self.assertEqual(ws.col_count, 4)
        self.assertEqual(ws.table()[2], ["2026-12-10", "", "", 1])

    def test_user_columns_and_formulas_are_kept(self):
        ws, state = FakeWorksheet(), {}
        entries = {"2026-12-09": {"a1": "no"}}
        sheets.sync_worksheet(ws, ITEMS, entries, state)
        ws.update([["My notes"]], range_name="D1")
        ws.update([["=B2+C2"]], range_name="D2")
        entries["2026-12-09"] = {"a1": "yes"}
        sheets.sync_worksheet(ws, ITEMS, entries, state)
        self.assertEqual(ws.table()[0], ["date", "Water", "Read", "My notes"])
        self.assertEqual(ws.table()[1], ["2026-12-09", 1, "", "=B2+C2"])

    def test_duplicate_names_get_distinct_columns(self):
        ws, state = FakeWorksheet(), {}
        items = [{"id": "a1", "name": "Walk"}, {"id": "b2", "name": "Walk"}]
        sheets.sync_worksheet(ws, items, {"2026-12-09": {"a1": "yes", "b2": "no"}}, state)
        self.assertEqual(ws.table(), [["date", "Walk", "Walk (2)"], ["2026-12-09", 1, 0]])


if __name__ == "__main__":
    unittest.main()
