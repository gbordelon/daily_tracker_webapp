"""Tests for prompt trees: validation, branching, re-ask rules, columns, edits, migration.

Run: python3 -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import core  # noqa: E402
import sheets  # noqa: E402

ROOT = "aaaaaa0001"


def exercise():
    """Exercised? yes -> which kinds (pick any) + how hard (pick one with numbers);
    no -> why not (pick one)."""
    return core.normalize_item({
        "id": ROOT, "name": "Exercise", "start": "2026-12-01", "end": None,
        "node": core.validate_node({
            "id": ROOT, "type": "yesno",
            "if_yes": {"id": "bbbbbb0001", "type": "group", "label": "Details", "children": [
                {"id": "bbbbbb0002", "type": "multi", "label": "Kind", "options": [
                    {"id": "cccccc0001", "label": "Run"}, {"id": "cccccc0002", "label": "Swim"}]},
                {"id": "bbbbbb0003", "type": "choice", "label": "Effort", "options": [
                    {"id": "cccccc0003", "label": "Easy", "value": 1},
                    {"id": "cccccc0004", "label": "Hard", "value": 3}]},
            ]},
            "if_no": {"id": "bbbbbb0004", "type": "choice", "label": "Why not", "options": [
                {"id": "cccccc0005", "label": "Tired"}, {"id": "cccccc0006", "label": "Busy"}]},
        }),
    })


class ValidationTests(unittest.TestCase):
    def test_depth_limit(self):
        deep = {"id": ROOT, "type": "yesno", "if_yes": {"id": "bbbbbb0001", "type": "yesno", "label": "2",
                "if_yes": {"id": "bbbbbb0002", "type": "yesno", "label": "3",
                           "if_yes": {"id": "bbbbbb0003", "type": "yesno", "label": "4"}}}}
        with self.assertRaisesRegex(ValueError, "3 levels"):
            core.validate_node(deep)
        del deep["if_yes"]["if_yes"]["if_yes"]
        core.validate_node(deep)  # 3 levels is fine

    def test_rules(self):
        bad = [
            ({"id": ROOT, "type": "choice", "options": [{"id": "cccccc0001", "label": "x"}]}, "at least 2"),
            ({"id": ROOT, "type": "group", "children": []}, "at least 1"),
            ({"id": ROOT, "type": "yesno", "if_yes": {"id": ROOT, "type": "yesno", "label": "x"}}, "duplicate"),
            ({"id": ROOT, "type": "yesno", "if_yes": {"id": "bbbbbb0001", "type": "yesno"}}, "can't be empty"),
            ({"id": ROOT, "type": "nope"}, "unknown"),
            ({"id": ROOT, "type": "choice", "options": [{"id": "cccccc0001", "label": "a", "value": "x"},
                                                        {"id": "cccccc0002", "label": "b"}]}, "number"),
        ]
        for node, msg in bad:
            with self.assertRaisesRegex(ValueError, msg):
                core.validate_node(node)

    def test_counts_only_for_yesno(self):
        self.assertFalse(core.validate_settings({"counts": True}, "choice")["counts"])
        self.assertTrue(core.validate_settings({}, "yesno")["counts"])
        self.assertEqual(core.validate_settings({}, "multi")["reask"], "if_skipped")


class BranchTests(unittest.TestCase):
    def test_branches_and_cleaning(self):
        it = exercise()
        raw = {ROOT: "yes", "bbbbbb0002": ["cccccc0001"], "bbbbbb0003": "cccccc0004",
               "bbbbbb0004": "cccccc0005"}  # "why not" was answered then the person said yes
        ans = core.clean_answers(it, raw)
        self.assertNotIn("bbbbbb0004", ans)  # branch not taken is dropped
        self.assertTrue(core.is_complete(it, ans))
        self.assertFalse(core.is_complete(it, {ROOT: "yes"}))
        self.assertTrue(core.is_complete(it, {ROOT: "no", "bbbbbb0004": "cccccc0006"}))
        self.assertEqual(core.clean_answers(it, {ROOT: "yes", "bbbbbb0002": ["zzzzzz9999"]}), {ROOT: "yes"})

    def test_reask_rules(self):
        simple = core.normalize_item({"id": ROOT, "name": "Water", "start": "2026-12-01"})
        L = core.is_locked
        self.assertTrue(L(simple, {ROOT: "yes"}))
        self.assertFalse(L(simple, {ROOT: "no"}))
        self.assertFalse(L(simple, {ROOT: "skip"}))
        simple["reask"] = "if_skipped"
        self.assertTrue(L(simple, {ROOT: "no"}))
        self.assertFalse(L(simple, {ROOT: "skip"}))
        simple["reask"] = "once"
        self.assertTrue(L(simple, {ROOT: "skip"}))
        self.assertFalse(L(simple, {}))

        it = exercise()  # until_done: a skipped follow-up means "ask again"
        self.assertFalse(L(it, {ROOT: "yes", "bbbbbb0002": "skip", "bbbbbb0003": "cccccc0003"}))
        self.assertTrue(L(it, {ROOT: "yes", "bbbbbb0002": [], "bbbbbb0003": "cccccc0003"}))

    def test_done_for_streaks(self):
        it = exercise()
        self.assertFalse(core.is_done(it, {ROOT: "no", "bbbbbb0004": "cccccc0005"}))
        self.assertTrue(core.is_done(it, {ROOT: "yes", "bbbbbb0002": [], "bbbbbb0003": "cccccc0003"}))


class EitherWayTests(unittest.TestCase):
    def item(self):
        return core.normalize_item({"id": ROOT, "name": "Meds", "start": "2026-12-01", "node": core.validate_node({
            "id": ROOT, "type": "yesno",
            "if_no": {"id": "bbbbbb0001", "type": "choice", "label": "Why not", "options": [
                {"id": "cccccc0001", "label": "Forgot"}, {"id": "cccccc0002", "label": "Ran out"}]},
            "then": {"id": "bbbbbb0002", "type": "choice", "label": "Mood", "options": [
                {"id": "cccccc0003", "label": "Good"}, {"id": "cccccc0004", "label": "Low"}]}})})

    def test_asked_after_yes_or_no_not_skip(self):
        it = self.item()
        vis = lambda ans: [n["id"] for n in core.visible(it["node"], ans)]  # noqa: E731
        self.assertEqual(vis({ROOT: "yes"}), [ROOT, "bbbbbb0002"])
        self.assertEqual(vis({ROOT: "no"}), [ROOT, "bbbbbb0001", "bbbbbb0002"])  # branch first, then either-way
        self.assertEqual(vis({ROOT: "skip"}), [ROOT])
        self.assertEqual(vis({}), [ROOT])
        self.assertFalse(core.is_complete(it, {ROOT: "yes"}))
        self.assertTrue(core.is_complete(it, {ROOT: "yes", "bbbbbb0002": "cccccc0003"}))

    def test_columns_and_depth(self):
        it = self.item()
        self.assertEqual([c[1] for c in core.item_columns(it)], ["Meds", "Meds › Why not", "Meds › Mood"])
        deep = {"id": ROOT, "type": "yesno", "then": {"id": "bbbbbb0001", "type": "yesno", "label": "2",
                "then": {"id": "bbbbbb0002", "type": "yesno", "label": "3",
                         "then": {"id": "bbbbbb0003", "type": "yesno", "label": "4"}}}}
        with self.assertRaisesRegex(ValueError, "3 levels"):
            core.validate_node(deep)

    def test_removing_either_way_keeps_history(self):
        it = self.item()
        new = core.validate_node({"id": ROOT, "type": "yesno"})
        it["retired"] = core.retire_removed(it, new)
        it["node"] = new
        self.assertIn("bbbbbb0002", [c[0] for c in core.item_columns(it)])
        self.assertEqual(core.item_cells(it, {ROOT: "yes", "bbbbbb0002": "cccccc0004"})["bbbbbb0002"], "Low")


class ColumnTests(unittest.TestCase):
    def test_columns_and_cells(self):
        it = exercise()
        cols = [(c[0], c[1]) for c in core.item_columns(it)]
        self.assertEqual(cols, [
            (ROOT, "Exercise"),
            ("bbbbbb0002.cccccc0001", "Exercise › Details › Kind › Run"),
            ("bbbbbb0002.cccccc0002", "Exercise › Details › Kind › Swim"),
            ("bbbbbb0003", "Exercise › Details › Effort"),
            ("bbbbbb0003.v", "Exercise › Details › Effort (number)"),
            ("bbbbbb0004", "Exercise › Why not"),
        ])
        ans = {ROOT: "yes", "bbbbbb0002": ["cccccc0002"], "bbbbbb0003": "cccccc0004"}
        self.assertEqual(core.item_cells(it, ans), {
            ROOT: 1, "bbbbbb0002.cccccc0001": 0, "bbbbbb0002.cccccc0002": 1,
            "bbbbbb0003": "Hard", "bbbbbb0003.v": 3})
        self.assertEqual(core.item_cells(it, ans, numeric=False)["bbbbbb0002.cccccc0002"], "yes")
        self.assertEqual(core.item_cells(it, {ROOT: "yes", "bbbbbb0002": "skip", "bbbbbb0003": "skip"}),
                         {ROOT: 1, "bbbbbb0002.cccccc0001": "", "bbbbbb0002.cccccc0002": "", "bbbbbb0003": "skip"})

    def test_checklist_cells(self):
        it = core.normalize_item({"id": ROOT, "name": "Morning", "start": "2026-12-01", "node": core.validate_node(
            {"id": ROOT, "type": "checklist", "options": [{"id": "cccccc0001", "label": "Teeth"},
                                                          {"id": "cccccc0002", "label": "Bed"}]})})
        self.assertEqual(core.item_cells(it, {ROOT: {"cccccc0001": "yes", "cccccc0002": "no"}}),
                         {f"{ROOT}.cccccc0001": 1, f"{ROOT}.cccccc0002": 0})
        self.assertTrue(core.valid_value(it["node"], {"cccccc0001": "yes"}))  # unset lines allowed
        self.assertTrue(core.valid_value(it["node"], {}))
        self.assertFalse(core.valid_value(it["node"], {"zzzzzz9999": "yes"}))
        self.assertEqual(core.item_cells(it, {ROOT: {"cccccc0001": "yes"}}), {f"{ROOT}.cccccc0001": 1})
        self.assertTrue(core.is_complete(it, {ROOT: {}}))

    def test_edit_keeps_history_columns(self):
        it = exercise()
        old_ans = {ROOT: "yes", "bbbbbb0002": ["cccccc0002"], "bbbbbb0003": "cccccc0004"}
        new = core.validate_node({
            "id": ROOT, "type": "yesno",
            "if_yes": {"id": "bbbbbb0002", "type": "multi", "label": "Kind", "options": [
                {"id": "cccccc0001", "label": "Running"}, {"id": "cccccc0009", "label": "Bike"}]}})
        it["retired"] = core.retire_removed(it, new)
        it["node"] = new
        ids = [c[0] for c in core.item_columns(it)]
        # current columns first, then the removed ones kept for history
        self.assertEqual(ids[:3], [ROOT, "bbbbbb0002.cccccc0001", "bbbbbb0002.cccccc0009"])
        for kept in ("bbbbbb0002.cccccc0002", "bbbbbb0003", "bbbbbb0003.v", "bbbbbb0004"):
            self.assertIn(kept, ids)
        names = dict((c[0], c[1]) for c in core.item_columns(it))
        self.assertEqual(names["bbbbbb0002.cccccc0001"], "Exercise › Kind › Running")  # renamed option
        cells = core.item_cells(it, old_ans)  # an old day still reports what was answered
        self.assertEqual(cells["bbbbbb0002.cccccc0002"], 1)
        self.assertEqual(cells["bbbbbb0003"], "Hard")
        # putting a removed part back drops its snapshot
        it2 = dict(it)
        it2["retired"] = core.retire_removed(it, exercise()["node"])
        self.assertFalse(any(s["node"]["id"] == "bbbbbb0003" for s in it2["retired"]))


class SheetSyncTests(unittest.TestCase):
    def test_tree_prompt_columns_sync_and_update_in_place(self):
        from test_sheets import FakeWorksheet
        ws, state, it = FakeWorksheet(), {}, exercise()
        entries = {"2026-12-10": {ROOT: {ROOT: "yes", "bbbbbb0002": ["cccccc0001"], "bbbbbb0003": "skip"}}}
        self.assertEqual(sheets.sync_worksheet(ws, [it], entries, state), (1, 0))
        t = ws.table()
        self.assertEqual(t[0][:3], ["date", "Exercise", "Exercise › Details › Kind › Run"])
        self.assertEqual(t[1][:6], ["2026-12-10", 1, 1, 0, "skip", ""])
        entries["2026-12-10"][ROOT]["bbbbbb0003"] = "cccccc0004"  # answered later that day
        self.assertEqual(sheets.sync_worksheet(ws, [it], entries, state), (0, 1))
        self.assertEqual(ws.table()[1][4:6], ["Hard", 3])
        self.assertEqual(len(ws.table()), 2)


class MigrationTests(unittest.TestCase):
    def test_old_goal_and_answers(self):
        it = core.normalize_item({"id": ROOT, "name": "Water", "start": "2026-12-01", "end": None})
        self.assertEqual(it["node"], {"id": ROOT, "type": "yesno"})
        self.assertEqual((it["reask"], it["allow_skip"], it["counts"]), ("until_done", True, True))
        self.assertEqual(core.normalize_day({ROOT: "yes"}), {ROOT: {ROOT: "yes"}})
        rows = sheets.sheet_rows([it], {"2026-12-01": {ROOT: "yes"}, "2026-12-02": {ROOT: {ROOT: "skip"}}})
        self.assertEqual(rows, {"2026-12-01": {ROOT: 1}, "2026-12-02": {ROOT: ""}})

    def test_charts_use_yesno_prompts_and_counts_flag(self):
        water = core.normalize_item({"id": ROOT, "name": "Water", "start": "2026-12-01"})
        mood = core.normalize_item({"id": "dddddd0001", "name": "Mood", "start": "2026-12-01",
                                    "node": {"id": "dddddd0001", "type": "choice", "options": [
                                        {"id": "cccccc0001", "label": "Ok"}, {"id": "cccccc0002", "label": "Meh"}]}})
        vit = core.normalize_item({"id": "dddddd0002", "name": "Vitamins", "start": "2026-12-01", "counts": False})
        entries = {"2026-12-01": {ROOT: {ROOT: "yes"}, "dddddd0001": {"dddddd0001": "cccccc0002"},
                                  "dddddd0002": {"dddddd0002": "no"}}}
        table = sheets.chart_table([water, mood, vit], entries)
        self.assertEqual(table[0], ["date", "All goals met", "Water", "Vitamins"])
        self.assertEqual(table[1][1], 1)  # Vitamins doesn't count toward all goals met


if __name__ == "__main__":
    unittest.main()
