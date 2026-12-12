"""Shared rules about prompts, used by the server, the CSV export and the Google Sheets sync.

A *prompt* (stored in items.json) is one thing asked each day. Its question is a tree of
nodes, at most MAX_DEPTH levels deep:

    yesno      Yes / No (/ Skip). Either answer may lead to a follow-up node (if_yes / if_no),
               and a third follow-up (then) can be asked after Yes or No alike.
    choice     pick one option ("scale"). Options may carry a number for charts.
    multi      pick any number of options (including none).
    checklist  several yes/no lines answered together.
    group      several nodes asked one after another (children).

The root node's id is the prompt's id, so a plain yes/no goal from earlier versions is
simply a prompt whose root is a yesno node with no follow-ups.

Answers for one prompt on one day are a flat dict {node_id: value}:
    yesno      "yes" | "no" | "skip"
    choice     option id | "skip"
    multi      [option ids] | "skip"
    checklist  {line id: "yes" | "no"} | "skip"   (lines left unset are simply missing)
"""
import copy
import re

TYPES = ("yesno", "choice", "multi", "checklist", "group")
REASK = ("until_done", "if_skipped", "once")
MAX_DEPTH = 3
MAX_OPTIONS = 20
MAX_CHILDREN = 10
ID_RE = re.compile(r"^[0-9a-f]{6,32}$")
SEP = " › "
FOLLOW_KEYS = ("if_yes", "if_no", "then")  # yes/no follow-ups: on Yes, on No, either way


# ---------- dates / tracking ----------
def active(item, d):
    """Was this prompt being asked on date d ('YYYY-MM-DD')?

    A prompt counts from the day it was added (start) until the day it was retired (end).
    If it was retired and later brought back, the gap is kept in `paused` as
    [[from, to), ...] so those days are still treated as "not tracked".
    This keeps history stable: adding, retiring or restoring a prompt never changes
    whether an earlier day had "all goals met".
    """
    if d < item["start"] or (item.get("end") and d >= item["end"]):
        return False
    return not any(a <= d < b for a, b in item.get("paused", []))


def unique_names(names):
    """Make names unique in order: 'Walk', 'Walk (2)', ..."""
    seen, out = {}, []
    for n in names:
        seen[n] = seen.get(n, 0) + 1
        out.append(n if seen[n] == 1 else f"{n} ({seen[n]})")
    return out


def column_names(items):
    """Unique names of the items themselves (used for chart series)."""
    return unique_names([it["name"] for it in items])


# ---------- migration from plain goals ----------
def normalize_item(it):
    """Upgrade an item from earlier versions in place and return it."""
    if "node" not in it:
        it["node"] = {"id": it["id"], "type": "yesno"}
    it["node"]["id"] = it["id"]
    it.setdefault("reask", "until_done" if it["node"]["type"] == "yesno" else "if_skipped")
    it.setdefault("allow_skip", True)
    it.setdefault("counts", it["node"]["type"] == "yesno")
    it.setdefault("retired", [])
    it.setdefault("paused", [])
    return it


def normalize_day(day):
    """Earlier versions stored {item_id: "yes"}; now {item_id: {node_id: value}}."""
    return {k: (v if isinstance(v, dict) else {k: v}) for k, v in (day or {}).items()}


def normalize_entries(entries):
    return {d: normalize_day(day) for d, day in entries.items()}


# ---------- validation ----------
def _text(v, what, limit):
    s = str(v or "").strip()[:limit]
    if not s:
        raise ValueError(f"{what} can't be empty")
    return s


def _id(v, ids):
    s = str(v or "")
    if not ID_RE.match(s):
        raise ValueError("bad id")
    if s in ids:
        raise ValueError("duplicate id")
    ids.add(s)
    return s


def validate_node(node, depth=1, ids=None, root=True):
    """Return a cleaned copy of a node tree, or raise ValueError with a readable message."""
    if ids is None:
        ids = set()
    if depth > MAX_DEPTH:
        raise ValueError(f"Follow-ups can go at most {MAX_DEPTH} levels deep.")
    if not isinstance(node, dict):
        raise ValueError("bad question")
    t = node.get("type")
    if t not in TYPES:
        raise ValueError("unknown question type")
    out = {"id": _id(node.get("id"), ids), "type": t}
    if not root:
        out["label"] = _text(node.get("label"), "A follow-up question", 80)

    if t in ("choice", "multi", "checklist"):
        opts = node.get("options") or []
        need = 2 if t == "choice" else 1
        if not isinstance(opts, list) or len(opts) < need:
            raise ValueError({"choice": "A pick-one question needs at least 2 choices.",
                              "multi": "A pick-any question needs at least 1 option.",
                              "checklist": "A checklist needs at least 1 line."}[t])
        if len(opts) > MAX_OPTIONS:
            raise ValueError(f"At most {MAX_OPTIONS} options.")
        oids, clean = set(), []
        for o in opts:
            c = {"id": _id(o.get("id"), oids), "label": _text(o.get("label"), "An option", 40)}
            if t == "choice" and o.get("value") not in (None, ""):
                try:
                    c["value"] = float(o["value"])
                    if c["value"].is_integer():
                        c["value"] = int(c["value"])
                except (TypeError, ValueError):
                    raise ValueError("A choice's number must be a number.") from None
            clean.append(c)
        out["options"] = clean

    if t == "yesno":
        for k in FOLLOW_KEYS:
            if node.get(k):
                out[k] = validate_node(node[k], depth + 1, ids, root=False)

    if t == "group":
        kids = node.get("children") or []
        if not kids:
            raise ValueError("A group needs at least 1 question.")
        if len(kids) > MAX_CHILDREN:
            raise ValueError(f"A group can hold at most {MAX_CHILDREN} questions.")
        out["children"] = [validate_node(k, depth + 1, ids, root=False) for k in kids]
    return out


def validate_settings(b, root_type):
    reask = b.get("reask") or ("until_done" if root_type == "yesno" else "if_skipped")
    if reask not in REASK:
        raise ValueError("bad re-ask setting")
    return {
        "reask": reask,
        "allow_skip": bool(b.get("allow_skip", True)),
        "counts": bool(b.get("counts", root_type == "yesno")) and root_type == "yesno",
    }


# ---------- walking trees ----------
def walk(node, path=()):
    """Every node with its label path (labels of ancestors and itself, root excluded)."""
    here = path + ((node["label"],) if "label" in node else ())
    yield node, here
    for k in FOLLOW_KEYS:
        if node.get(k):
            yield from walk(node[k], here)
    for c in node.get("children", []):
        yield from walk(c, here)


def visible(node, ans):
    """Nodes that are asked given the answers so far (branches not taken are skipped)."""
    yield node
    if node["type"] == "yesno":
        a = ans.get(node["id"])
        nxt = node.get("if_yes") if a == "yes" else node.get("if_no") if a == "no" else None
        if nxt:
            yield from visible(nxt, ans)
        if a in ("yes", "no") and node.get("then"):  # asked after either answer, not after a skip
            yield from visible(node["then"], ans)
    for c in node.get("children", []):
        yield from visible(c, ans)


def valid_value(node, v):
    t = node["type"]
    if t == "group":
        return False
    if v == "skip":
        return True
    ids = [o["id"] for o in node.get("options", [])]
    if t == "yesno":
        return v in ("yes", "no")
    if t == "choice":
        return v in ids
    if t == "multi":
        return isinstance(v, list) and all(x in ids for x in v) and len(set(v)) == len(v)
    if t == "checklist":
        # Lines may be left unset: Next works with an unfinished checklist.
        return isinstance(v, dict) and set(v) <= set(ids) and all(x in ("yes", "no") for x in v.values())
    return False


def clean_answers(item, raw):
    """Keep only valid answers for nodes that are actually asked."""
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for n in visible(item["node"], raw):
        if n["type"] != "group" and valid_value(n, raw.get(n["id"])):
            out[n["id"]] = copy.deepcopy(raw[n["id"]])
    return out


def is_complete(item, ans):
    return all(n["id"] in ans for n in visible(item["node"], ans) if n["type"] != "group")


def has_skip(item, ans):
    return any(ans.get(n["id"]) == "skip" for n in visible(item["node"], ans))


def root_answer(item, ans):
    return (ans or {}).get(item["id"])


def is_done(item, ans):
    """Counted as done for streaks: yes/no root answered yes; other roots fully answered."""
    if not ans or has_skip(item, ans) or not is_complete(item, ans):
        return False
    return item["node"]["type"] != "yesno" or root_answer(item, ans) == "yes"


def is_locked(item, ans):
    """True when a prompt saved today should not be asked again today."""
    if not ans:
        return False
    r = item.get("reask", "until_done")
    if r == "once":
        return True
    complete = is_complete(item, ans) and not has_skip(item, ans)
    if r == "if_skipped":
        return complete
    return complete and (item["node"]["type"] != "yesno" or root_answer(item, ans) == "yes")


def outcome(item, ans):
    """One word per prompt per day, for stats: yes / no / skip / answered."""
    if not ans:
        return None
    if item["node"]["type"] == "yesno":
        return root_answer(item, ans)
    return "skip" if root_answer(item, ans) == "skip" else "answered"


# ---------- columns for CSV / Google Sheets ----------
def node_columns(node, path):
    """[(column id, label, kind)] for one node. kind: yesno | choice | value | flag"""
    label = SEP.join(path)
    t, nid = node["type"], node["id"]
    if t == "yesno":
        return [(nid, label, "yesno")]
    if t == "choice":
        cols = [(nid, label, "choice")]
        if any("value" in o for o in node["options"]):
            cols.append((nid + ".v", label + " (number)", "value"))
        return cols
    if t in ("multi", "checklist"):
        return [(f"{nid}.{o['id']}", label + SEP + o["label"], "flag") for o in node["options"]]
    return []


def item_columns(item):
    """Current columns first, then columns kept from parts that were removed by edits."""
    seen, out = set(), []
    for n, path in walk(item["node"], (item["name"],)):
        for c in node_columns(n, path):
            if c[0] not in seen:
                seen.add(c[0])
                out.append(c)
    for snap in item.get("retired", []):
        for c in node_columns(snap["node"], tuple(snap["path"])):
            if c[0] not in seen:
                seen.add(c[0])
                out.append(c)
    return out


def _node_cells(node, ans, numeric):
    t, nid = node["type"], node["id"]
    if nid not in ans:
        return {}
    v = ans[nid]
    yes, no, skip = (1, 0, "") if numeric else ("yes", "no", "skip")
    if t == "yesno":
        return {nid: {"yes": yes, "no": no}.get(v, skip)}
    if t == "choice":
        if v == "skip":
            return {nid: "skip"}
        opt = next((o for o in node["options"] if o["id"] == v), None)
        if not opt:
            return {}
        cells = {nid: opt["label"]}
        if any("value" in o for o in node["options"]):
            cells[nid + ".v"] = opt.get("value", "")
        return cells
    if t in ("multi", "checklist"):
        cells = {}
        for o in node["options"]:
            key = f"{nid}.{o['id']}"
            if v == "skip":
                cells[key] = skip
            elif t == "multi":
                cells[key] = yes if o["id"] in v else no
            elif o["id"] in v:
                cells[key] = yes if v[o["id"]] == "yes" else no
        return cells
    return {}


def item_cells(item, ans, numeric=True):
    """{column id: value} for one prompt's answers on one day.

    Saved answers were cleaned against the tree of that day, so any answer present is
    reported, even if a later edit moved or removed that part of the question.
    """
    cells = {}
    if not ans:
        return cells
    for snap in item.get("retired", []):
        cells.update(_node_cells(snap["node"], ans, numeric))
    for n, _ in walk(item["node"]):
        cells.update(_node_cells(n, ans, numeric))
    return cells


def retire_removed(item, new_node):
    """Before replacing item's tree: snapshot every old node whose columns would vanish."""
    new_item = dict(item, node=new_node)
    keep = {c[0] for c in item_columns(dict(new_item, retired=[]))}
    retired = [s for s in item.get("retired", [])]
    have = {(s["node"]["id"], tuple(c[0] for c in node_columns(s["node"], tuple(s["path"])))) for s in retired}
    for n, path in walk(item["node"], (item["name"],)):
        cols = node_columns(n, path)
        if any(c[0] not in keep for c in cols):
            snap = {k: copy.deepcopy(v) for k, v in n.items() if k not in FOLLOW_KEYS + ("children",)}
            key = (snap["id"], tuple(c[0] for c in cols))
            if key not in have:
                retired.append({"node": snap, "path": list(path)})
                have.add(key)
    # drop snapshots whose columns are all back in the current tree
    return [s for s in retired
            if any(c[0] not in keep for c in node_columns(s["node"], tuple(s["path"])))]
