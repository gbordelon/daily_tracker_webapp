"""Shared rules about goals, used by the server and the Google Sheets sync."""


def active(item, d):
    """Was this goal being tracked on date d ('YYYY-MM-DD')?

    A goal counts from the day it was added (start) until the day it was retired (end).
    If it was retired and later brought back, the gap is kept in `paused` as
    [[from, to), ...] so those days are still treated as "not tracked".
    This is what keeps history stable: adding, retiring or restoring a goal never
    changes whether an earlier day had "all goals met".
    """
    if d < item["start"] or (item.get("end") and d >= item["end"]):
        return False
    return not any(a <= d < b for a, b in item.get("paused", []))


def column_names(items):
    """Unique column names in goal order (two goals may share a name)."""
    seen, out = {}, []
    for it in items:
        n = it["name"]
        seen[n] = seen.get(n, 0) + 1
        out.append(n if seen[n] == 1 else f"{n} ({seen[n]})")
    return out
