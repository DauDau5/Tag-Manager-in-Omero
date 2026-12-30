import csv
import json
import os
import queue
import re
import threading
import tkinter as tk
from collections import defaultdict
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from omero.gateway import BlitzGateway
from omero.model import AnnotationAnnotationLinkI, TagAnnotationI
from omero.rtypes import rstring, unwrap
from omero.sys import ParametersI

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
APP_TITLE = "OMERO ROI Tag Manager"
DEFAULT_HOST = ""   # e.g. "omero.example.org"
DEFAULT_PORT = 4064
SETTINGS_FILE = os.path.join(os.path.expanduser("~"), ".omero_roi_tagsets.json")

TAGSET_NS = "openmicroscopy.org/omero/insight/tagset"

# category key -> (tag set name shown in OMERO, tag set description)
CATEGORIES = {
    "taxonomy": ("Taxonomy", "Species / taxa identified in ROIs"),
    "features": (
        "Features",
        "ROI features and labels (good_photograph, contamination, ...)",
    ),
}

# Old tag set names that are renamed to the current one when found
LEGACY_TAGSET_NAMES = {
    "features": ["Classification", "Clasificacion", "Clasificación"],
}

CATEGORY_ALIASES = {
    "taxonomy": "taxonomy", "taxonomia": "taxonomy", "taxonomía": "taxonomy",
    "species": "taxonomy", "especies": "taxonomy", "especie": "taxonomy",
    "features": "features", "feature": "features",
    "caracteristicas": "features", "características": "features",
    # old names still accepted in CSV files
    "classification": "features", "clasificacion": "features",
    "clasificación": "features", "comment": "features",
    "comentario": "features", "label": "features",
}

TAG_COLUMN_NAMES = ("tag", "name", "species", "especie", "taxon")
SYSTEM_GROUPS = {"system", "user", "guest"}
SAVE_CHUNK = 500


# ---------------------------------------------------------------------------
# Core helpers (no GUI)
# ---------------------------------------------------------------------------
def normalize_category(value, where=""):
    key = (value or "").strip().lower()
    if key not in CATEGORY_ALIASES:
        raise ValueError(f"Unknown value '{value}' in column 'category'{where}. "
                         f"Use: {', '.join(CATEGORIES)}")
    return CATEGORY_ALIASES[key]


def norm_name(name):
    """Key used to MATCH tag names (names are always saved exactly as typed).
    'Laevigatosporites sp.', 'laevigatosporites_sp' and 'Laevigatosporites  sp'
    are treated as the same tag."""
    s = (name or "").strip().lower().replace("_", " ")
    s = re.sub(r"\s+", " ", s)
    return s.rstrip(". ").strip()


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def read_csv(path, default_category):
    """Return list of dicts: {tag, description, category, group, source}."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        sample = f.read(4096)
        f.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        all_rows = [r for r in csv.reader(f, dialect) if any(c.strip() for c in r)]

    if not all_rows:
        raise ValueError(f"{os.path.basename(path)} is empty")

    header = [h.strip().lower() for h in all_rows[0]]
    tag_idx = next((header.index(c) for c in TAG_COLUMN_NAMES if c in header), None)

    if tag_idx is None:
        if len(header) == 1:  # headerless single-column list
            header, tag_idx, data, first_line = ["tag"], 0, all_rows, 1
        else:
            raise ValueError(f"{os.path.basename(path)} needs a column named one "
                             f"of: {', '.join(TAG_COLUMN_NAMES)}")
    else:
        data, first_line = all_rows[1:], 2

    def col(row, name):
        if name in header:
            i = header.index(name)
            return row[i].strip() if i < len(row) else ""
        return ""

    out = []
    src = os.path.basename(path)
    for n, row in enumerate(data, start=first_line):
        tag = row[tag_idx].strip() if tag_idx < len(row) else ""
        if not tag:
            continue
        # 'category' = tag set of the row (taxonomy | features);
        # 'group' still accepted for files made with the previous version
        cat_raw = col(row, "category") or col(row, "group") or default_category
        out.append({
            "tag": tag,
            "description": col(row, "description"),
            "category": normalize_category(cat_raw, f" ({src}, line {n})"),
            "group": "",
            "source": src,
        })
    return out


def parse_tag_text(text):
    """Tags typed by hand: one per line and/or comma separated."""
    tags, seen = [], set()
    for part in re.split(r"[\n,]", text):
        t = part.strip()
        if t and norm_name(t) not in seen:
            seen.add(norm_name(t))
            tags.append(t)
    return tags


def resolve_group(conn, ref, member_ids, log):
    ref = str(ref).strip()
    if not ref:
        return None
    if ref.isdigit():
        g = conn.getObject("ExperimenterGroup", int(ref))
    else:
        g = conn.getObject("ExperimenterGroup", attributes={"name": ref})
    if g is None:
        log(f"  ! group '{ref}' not found, skipped")
        return None
    if g.getId() not in member_ids and not conn.isAdmin():
        log(f"  ! you are not a member of '{g.getName()}', skipped")
        return None
    return g


class GroupTags:
    """Snapshot of tags / tag sets / memberships in one group."""

    def __init__(self, conn, group, log):
        self.conn = conn
        self.group = group
        self.gid = group.getId()
        self.log = log
        self.ctx = {"omero.group": str(self.gid)}
        self.qs = conn.getQueryService()
        self.us = conn.getUpdateService()
        self.my_id = conn.getUserId()
        self.reload()

    def reload(self):
        tags = self.qs.findAllByQuery(
            "select t from TagAnnotation t join fetch t.details.owner",
            ParametersI(), self.ctx)
        self.tagsets = {}
        self.tags = defaultdict(list)
        self.by_id = {}
        for t in tags:
            self.by_id[t.id.val] = t
            name = (unwrap(t.textValue) or "").strip()
            if unwrap(t.ns) == TAGSET_NS:
                self.tagsets.setdefault(name.lower(), t)
            else:
                self.tags[norm_name(name)].append(t)

        p = ParametersI()
        p.add("ns", rstring(TAGSET_NS))
        links = self.qs.findAllByQuery(
            "select l from AnnotationAnnotationLink l "
            "join fetch l.parent p join fetch l.child c where p.ns = :ns",
            p, self.ctx)
        self.children = defaultdict(set)
        self.parents = defaultdict(set)
        for l in links:
            self.children[l.parent.id.val].add(l.child.id.val)
            self.parents[l.child.id.val].add(l.parent.id.val)

    def pick_existing(self, name, tagset_id):
        cands = self.tags.get(norm_name(name), [])
        if not cands:
            return None
        if tagset_id is not None:
            for t in cands:
                if t.id.val in self.children.get(tagset_id, ()):
                    return t
        for t in cands:
            if t.details.owner.id.val == self.my_id:
                return t
        return cands[0]

    def find_tagset(self, category):
        """Current tag set of a category, or its legacy-named one (e.g. the old
        'Classification' for 'features'). None if the group has neither."""
        ts = self.tagsets.get(CATEGORIES[category][0].lower())
        if ts is None:
            for old in LEGACY_TAGSET_NAMES.get(category, []):
                ts = self.tagsets.get(old.lower())
                if ts is not None:
                    break
        return ts

    def ensure_tagset(self, category, dry_run):
        name, desc = CATEGORIES[category]
        ts = self.tagsets.get(name.lower())
        if ts is not None:
            return ts.id.val
        for old in LEGACY_TAGSET_NAMES.get(category, []):
            legacy = self.tagsets.get(old.lower())
            if legacy is None:
                continue
            self.log(f"    ~ tag set '{unwrap(legacy.textValue)}' renamed to '{name}'")
            if not dry_run:
                legacy.setTextValue(rstring(name))
                legacy.setDescription(rstring(desc))
                legacy = self.us.saveAndReturnObject(legacy, self.ctx)
            del self.tagsets[old.lower()]
            self.tagsets[name.lower()] = legacy
            return legacy.id.val
        self.log(f"    + tag set '{name}' (new)")
        if dry_run:
            return None
        obj = TagAnnotationI()
        obj.setTextValue(rstring(name))
        obj.setNs(rstring(TAGSET_NS))
        obj.setDescription(rstring(desc))
        obj = self.us.saveAndReturnObject(obj, self.ctx)
        self.tagsets[name.lower()] = obj
        return obj.id.val

    def apply(self, rows, dry_run):
        stats = defaultdict(int)
        self.skipped = []          # [(tag, tag set name)] already there
        by_cat = defaultdict(dict)
        for r in rows:
            key = norm_name(r["tag"])
            if key in by_cat[r["category"]]:
                self.log(f"    = '{r['tag']}' duplicated in input, ignored")
                stats["duplicates"] += 1
                continue
            by_cat[r["category"]][key] = r

        for category, items in by_cat.items():
            ts_name = CATEGORIES[category][0]
            other_ids = {self.find_tagset(c).id.val for c in CATEGORIES
                         if c != category and self.find_tagset(c) is not None}
            ts_id = self.ensure_tagset(category, dry_run)
            self.log(f"    [{ts_name}] {len(items)} tag(s)")

            to_create, to_link = [], []
            for r in items.values():
                existing = self.pick_existing(r["tag"], ts_id)
                if existing is None:
                    to_create.append(r)
                    continue
                tid = existing.id.val
                ex_name = unwrap(existing.textValue)
                if ex_name != r["tag"]:
                    self.log(f"      ~ '{r['tag']}' matches existing '{ex_name}'"
                             " (different spelling, existing one is used)")
                if self.parents.get(tid, set()) & other_ids:
                    self.log(f"      ~ '{r['tag']}' is also in another tag set")
                if ts_id is not None and tid in self.children.get(ts_id, ()):
                    stats["already"] += 1
                    self.skipped.append((r["tag"], ts_name))
                    self.log(f"      = '{r['tag']}' already in {ts_name}, skipped")
                else:
                    to_link.append(tid)
                    self.log(f"      -> link existing '{unwrap(existing.textValue)}'"
                             f" (id {tid})")
            for r in to_create:
                self.log(f"      + create '{r['tag']}'")

            stats["created"] += len(to_create)
            stats["linked"] += len(to_link)
            if dry_run:
                continue

            new_ids = []
            for batch in chunks(to_create, SAVE_CHUNK):
                objs = []
                for r in batch:
                    t = TagAnnotationI()
                    t.setTextValue(rstring(r["tag"]))
                    if r["description"]:
                        t.setDescription(rstring(r["description"]))
                    objs.append(t)
                saved = self.us.saveAndReturnArray(objs, self.ctx)
                new_ids.extend(t.id.val for t in saved)

            for batch in chunks(to_link + new_ids, SAVE_CHUNK):
                links = []
                for tid in batch:
                    l = AnnotationAnnotationLinkI()
                    l.setParent(TagAnnotationI(ts_id, False))
                    l.setChild(TagAnnotationI(tid, False))
                    links.append(l)
                try:
                    self.us.saveArray(links, self.ctx)
                except Exception as e:
                    self.log(f"      ! link batch failed: {e}")
                    stats["errors"] += len(batch)

        if not dry_run:
            self.reload()
        return stats

    def classify(self, row):
        """Status of one row in this group without writing:
        'new' | 'in_set' (already there, will be skipped) | 'link' (tag exists
        but not in the tag set). Second value: also in the other tag set."""
        ts = self.find_tagset(row["category"])
        ts_id = ts.id.val if ts is not None else None
        other_ids = {self.find_tagset(c).id.val for c in CATEGORIES
                     if c != row["category"] and self.find_tagset(c) is not None}
        ex = self.pick_existing(row["tag"], ts_id)
        if ex is None:
            return "new", False, None
        other = bool(self.parents.get(ex.id.val, set()) & other_ids)
        ex_name = unwrap(ex.textValue)
        if ts_id is not None and ex.id.val in self.children.get(ts_id, ()):
            return "in_set", other, ex_name
        return "link", other, ex_name

    def tree_data(self):
        """{tagset name: [tag names]} plus '(not in any tag set)' bucket."""
        out, in_sets = {}, set()
        for ts in sorted(self.tagsets.values(), key=lambda t: unwrap(t.textValue).lower()):
            kids = self.children.get(ts.id.val, set())
            in_sets |= kids
            out[unwrap(ts.textValue)] = sorted(
                (unwrap(self.by_id[c].textValue) for c in kids if c in self.by_id),
                key=str.lower)
        loose = sorted({unwrap(t.textValue) for lst in self.tags.values()
                        for t in lst if t.id.val not in in_sets}, key=str.lower)
        if loose:
            out["(not in any tag set)"] = loose
        return out


def run_writes(conn, plan, dry_run, log):
    """plan: iterable of (group_wrapper, rows)."""
    total = defaultdict(int)
    skipped = []   # [(group name, tag, tag set)]
    for group, rows in plan:
        log(f"\n== {group.getName()} (id {group.getId()}) ==")
        gt = GroupTags(conn, group, log)
        s = gt.apply(rows, dry_run)
        skipped += [(group.getName(), t, ts) for t, ts in gt.skipped]
        for k, v in s.items():
            total[k] += v
        log(f"    created {s['created']}, linked {s['linked']}, "
            f"already there {s['already']}"
            + (f", errors {s['errors']}" if s["errors"] else ""))
    log("\nTOTAL: created {created}, linked {linked}, already there {already}"
        .format(**{k: total[k] for k in ("created", "linked", "already")})
        + (f", errors {total['errors']}" if total["errors"] else "")
        + ("   [DRY RUN - nothing written]" if dry_run else "   [DONE]"))
    if skipped:
        log(f"\nALREADY THERE, SKIPPED ({len(skipped)}):")
        for g, t, ts in skipped:
            log(f"  - {t}   [{ts} @ {g}]")
    total = dict(total)
    total["skipped"] = skipped
    return total


# ---------------------------------------------------------------------------
# GUI - step-by-step small windows
#   Login -> Groups -> Menu -> (CSV files -> Preview | Manual | View) -> Run
# ---------------------------------------------------------------------------
def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(settings):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2)
    except Exception:
        pass


class Controller:
    """Holds the session state and moves between step windows."""

    def __init__(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.conn = None
        self.fullname = ""
        self.groups = []          # [(id, name)] groups the user belongs to
        self.selected_ids = []    # ids picked in the list (to reselect on Back)
        self.extra_refs = ""      # text typed in the extra IDs field
        self.targets = []         # resolved group wrappers
        self.csv_files = []       # [[path, category]]
        self.settings = load_settings()
        self.q = queue.Queue()
        self.win = None
        self.busy = False
        self.log_sink = None
        self.root.after(100, self._drain)

    # --- navigation ---
    def show(self, cls, *args):
        if self.win is not None:
            self.win.destroy()
            self.win = None
        self.win = cls(self, *args)

    def quit(self):
        if self.busy and not messagebox.askyesno(
                APP_TITLE, "An operation is running. Quit anyway?", parent=self.win):
            return
        try:
            if self.conn is not None:
                self.conn.close()
        except Exception:
            pass
        self.root.destroy()

    def logout(self):
        try:
            if self.conn is not None:
                self.conn.close()
        except Exception:
            pass
        self.conn, self.groups, self.targets = None, [], []
        self.selected_ids, self.extra_refs = [], ""
        self.show(LoginWindow)

    # --- background work ---
    def log(self, msg):
        self.q.put(("log", msg))

    def run_bg(self, fn, on_done=None):
        if self.busy:
            return
        self.busy = True
        if self.win is not None and self.win.winfo_exists():
            self.win.set_busy(True)

        def worker():
            try:
                res = fn()
            except Exception as e:
                self.log(f"ERROR: {e}")
                res = e
            self.q.put(("done", on_done, res))

        threading.Thread(target=worker, daemon=True).start()

    def _drain(self):
        try:
            while True:
                kind, *payload = self.q.get_nowait()
                if kind == "log":
                    if self.log_sink is not None:
                        self.log_sink(payload[0])
                elif kind == "done":
                    cb, res = payload
                    self.busy = False
                    if self.win is not None and self.win.winfo_exists():
                        self.win.set_busy(False)
                    if cb is not None:
                        cb(res)
        except queue.Empty:
            pass
        self.root.after(100, self._drain)

    def mainloop(self):
        self.show(LoginWindow)
        self.root.mainloop()


class StepWindow(tk.Toplevel):
    step_title = ""
    size = (400, 300)
    resizable_ = False

    def __init__(self, ctl):
        super().__init__(ctl.root)
        self.ctl = ctl
        self.title(f"{APP_TITLE} — {self.step_title}")
        self.protocol("WM_DELETE_WINDOW", ctl.quit)
        self.resizable(self.resizable_, self.resizable_)
        self.buttons = []
        self.body = ttk.Frame(self, padding=12)
        self.body.pack(fill="both", expand=True)
        self.build()
        self._center(*self.size)
        self.lift()
        self.focus_force()

    def build(self):
        pass

    def _center(self, w, h):
        self.update_idletasks()
        x = (self.winfo_screenwidth() - w) // 2
        y = (self.winfo_screenheight() - h) // 3
        self.geometry(f"{w}x{h}+{x}+{y}")

    def btn(self, parent, text, cmd, **pack):
        b = ttk.Button(parent, text=text, command=cmd)
        b.pack(**pack)
        self.buttons.append(b)
        return b

    def set_busy(self, busy):
        for b in self.buttons:
            try:
                b.configure(state="disabled" if busy else "normal")
            except tk.TclError:
                pass
        self.configure(cursor="watch" if busy else "")

    def info(self, msg):
        messagebox.showinfo(APP_TITLE, msg, parent=self)

    def warn(self, msg):
        messagebox.showwarning(APP_TITLE, msg, parent=self)

    def error(self, msg):
        messagebox.showerror(APP_TITLE, msg, parent=self)

    def groups_label(self):
        names = ", ".join(g.getName() for g in self.ctl.targets)
        return names if len(names) < 70 else names[:67] + "…"


# ---------------- Step 1: login ----------------
class LoginWindow(StepWindow):
    step_title = "Login"
    size = (360, 250)

    def build(self):
        s = self.ctl.settings
        self.v_host = tk.StringVar(value=s.get("host", DEFAULT_HOST))
        self.v_port = tk.StringVar(value=str(s.get("port", DEFAULT_PORT)))
        self.v_user = tk.StringVar(value=s.get("user", ""))
        self.v_pass = tk.StringVar()
        self.v_status = tk.StringVar()

        ttk.Label(self.body, text="Connect to OMERO",
                  font=("TkDefaultFont", 11, "bold")).grid(row=0, column=0, columnspan=2, pady=(0, 8))
        rows = [("Host", self.v_host, None), ("Port", self.v_port, None),
                ("User", self.v_user, None), ("Password", self.v_pass, "•")]
        entries = []
        for i, (lbl, var, show) in enumerate(rows, start=1):
            ttk.Label(self.body, text=lbl).grid(row=i, column=0, sticky="e", padx=4, pady=3)
            e = ttk.Entry(self.body, textvariable=var, width=28, show=show or "")
            e.grid(row=i, column=1, sticky="we", pady=3)
            entries.append(e)
        entries[-1].bind("<Return>", lambda e: self.on_connect())
        (entries[3] if self.v_user.get() else entries[2]).focus_set()

        ttk.Label(self.body, textvariable=self.v_status, foreground="gray").grid(
            row=5, column=0, columnspan=2, pady=(6, 0))
        bf = ttk.Frame(self.body)
        bf.grid(row=6, column=0, columnspan=2, pady=8)
        self.btn(bf, "Connect", self.on_connect, side="left", padx=4)
        self.btn(bf, "Exit", self.ctl.quit, side="left", padx=4)

    def on_connect(self):
        host, user, pw = self.v_host.get().strip(), self.v_user.get().strip(), self.v_pass.get()
        try:
            port = int(self.v_port.get())
        except ValueError:
            return self.error("Port must be a number.")
        if not (host and user and pw):
            return self.warn("Fill host, user and password.")
        self.v_status.set("Connecting…")

        def job():
            conn = BlitzGateway(user, pw, host=host, port=port, secure=True)
            if not conn.connect():
                raise RuntimeError("Login failed. Check user, password and host.")
            conn.c.enableKeepAlive(60)
            groups = sorted(((g.getId(), g.getName()) for g in conn.getGroupsMemberOf()
                             if g.getName() not in SYSTEM_GROUPS), key=lambda x: x[1].lower())
            return conn, groups, conn.getUser().getFullName()

        def done(res):
            if isinstance(res, Exception):
                self.v_status.set("")
                return self.error(str(res))
            self.ctl.conn, self.ctl.groups, self.ctl.fullname = res
            self.ctl.settings.update({"host": host, "port": port, "user": user})
            save_settings(self.ctl.settings)
            self.ctl.show(GroupsWindow)

        self.ctl.run_bg(job, done)


# ---------------- Step 2: groups ----------------
class GroupsWindow(StepWindow):
    step_title = "Groups"
    size = (420, 470)
    resizable_ = True

    def build(self):
        ttk.Label(self.body, text=f"Hi {self.ctl.fullname}. Select the target group(s):").pack(anchor="w")
        lf = ttk.Frame(self.body)
        lf.pack(fill="both", expand=True, pady=6)
        self.lb = tk.Listbox(lf, selectmode="extended", exportselection=False)
        sb = ttk.Scrollbar(lf, orient="vertical", command=self.lb.yview)
        self.lb.configure(yscrollcommand=sb.set)
        self.lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for i, (gid, name) in enumerate(self.ctl.groups):
            self.lb.insert("end", f"{name}   (id {gid})")
            if gid in self.ctl.selected_ids:
                self.lb.select_set(i)

        sf = ttk.Frame(self.body)
        sf.pack(fill="x")
        ttk.Button(sf, text="All", width=6, command=lambda: self.lb.select_set(0, "end")).pack(side="left")

        ttk.Label(self.body, text="Or type group IDs / names (comma separated):").pack(anchor="w", pady=(10, 0))
        self.v_extra = tk.StringVar(value=self.ctl.extra_refs)
        ttk.Entry(self.body, textvariable=self.v_extra).pack(fill="x")

        bf = ttk.Frame(self.body)
        bf.pack(fill="x", pady=(12, 0))
        self.btn(bf, "Log out", self.ctl.logout, side="left")
        self.btn(bf, "Next  ›", self.on_next, side="right")

    def on_next(self):
        ids = [self.ctl.groups[i][0] for i in self.lb.curselection()]
        extra = [x.strip() for x in re.split(r"[,;]", self.v_extra.get()) if x.strip()]
        refs = [str(i) for i in ids] + [e for e in extra if e not in map(str, ids)]
        if not refs:
            return self.warn("Select at least one group or type an ID.")
        self.ctl.selected_ids, self.ctl.extra_refs = ids, self.v_extra.get()
        warnings = []

        def job():
            conn = self.ctl.conn
            member_ids = {g.getId() for g in conn.getGroupsMemberOf()}
            out, seen = [], set()
            for r in refs:
                g = resolve_group(conn, r, member_ids, warnings.append)
                if g is not None and g.getId() not in seen:
                    seen.add(g.getId())
                    out.append(g)
            return out

        def done(res):
            if isinstance(res, Exception):
                return self.error(str(res))
            if warnings:
                self.warn("\n".join(w.strip() for w in warnings))
            if not res:
                return
            self.ctl.targets = res
            self.ctl.show(MenuWindow)

        self.ctl.run_bg(job, done)


# ---------------- Step 3: menu ----------------
class MenuWindow(StepWindow):
    step_title = "What do you want to do?"
    size = (380, 370)

    def build(self):
        ttk.Label(self.body, text="Target group(s):", foreground="gray").pack(anchor="w")
        ttk.Label(self.body, text=self.groups_label(), wraplength=340,
                  font=("TkDefaultFont", 10, "bold")).pack(anchor="w", pady=(0, 12))
        for text, cmd in [
            ("Load tags from CSV files", lambda: self.ctl.show(CsvFilesWindow)),
            ("Add tags manually", lambda: self.ctl.show(ManualWindow)),
            ("View tags of the group(s)", lambda: self.ctl.show(ViewWindow)),
            ("Search species across groups", lambda: self.ctl.show(SearchWindow)),
            ("Change groups", lambda: self.ctl.show(GroupsWindow)),
        ]:
            self.btn(self.body, text, cmd, fill="x", pady=3)
        bf = ttk.Frame(self.body)
        bf.pack(fill="x", side="bottom")
        self.btn(bf, "Log out", self.ctl.logout, side="left")
        self.btn(bf, "Exit", self.ctl.quit, side="right")


# ---------------- Step 4a: CSV files ----------------
class CsvFilesWindow(StepWindow):
    step_title = "CSV files"
    size = (640, 380)
    resizable_ = True

    def build(self):
        ttk.Label(self.body, text="Add the CSV files and set the category of each one.").pack(anchor="w")
        tf = ttk.Frame(self.body)
        tf.pack(fill="both", expand=True, pady=6)
        self.tv = ttk.Treeview(tf, columns=("category", "file"), show="headings", height=8)
        self.tv.heading("category", text="Category")
        self.tv.heading("file", text="File")
        self.tv.column("category", width=110, stretch=False)
        self.tv.column("file", width=460)
        self.tv.pack(fill="both", expand=True)

        cf = ttk.Frame(self.body)
        cf.pack(fill="x")
        ttk.Label(cf, text="Category:").pack(side="left")
        self.v_cat = tk.StringVar(value="taxonomy")
        ttk.Combobox(cf, textvariable=self.v_cat, values=list(CATEGORIES),
                     state="readonly", width=14).pack(side="left", padx=4)
        self.btn(cf, "Add files…", self.on_add, side="left", padx=2)
        self.btn(cf, "Set category to selected", self.on_set_cat, side="left", padx=2)
        self.btn(cf, "Remove", self.on_remove, side="left", padx=2)

        bf = ttk.Frame(self.body)
        bf.pack(fill="x", pady=(12, 0))
        self.btn(bf, "‹  Back", lambda: self.ctl.show(MenuWindow), side="left")
        self.btn(bf, "Preview  ›", self.on_next, side="right")
        self.refresh()

    def refresh(self):
        self.tv.delete(*self.tv.get_children())
        for i, (p, c) in enumerate(self.ctl.csv_files):
            self.tv.insert("", "end", iid=str(i), values=(c, p))

    def on_add(self):
        paths = filedialog.askopenfilenames(
            parent=self, title="Select CSV files",
            initialdir=self.ctl.settings.get("last_dir", os.path.expanduser("~")),
            filetypes=[("CSV / text", "*.csv *.tsv *.txt"), ("All files", "*.*")])
        if not paths:
            return
        self.ctl.settings["last_dir"] = os.path.dirname(paths[0])
        save_settings(self.ctl.settings)
        have = {p for p, _ in self.ctl.csv_files}
        self.ctl.csv_files += [[p, self.v_cat.get()] for p in paths if p not in have]
        self.refresh()

    def on_set_cat(self):
        sel = self.tv.selection()
        if not sel:
            return self.info("Select a file in the list first.")
        for iid in sel:
            self.ctl.csv_files[int(iid)][1] = self.v_cat.get()
        self.refresh()

    def on_remove(self):
        for i in sorted((int(x) for x in self.tv.selection()), reverse=True):
            del self.ctl.csv_files[i]
        self.refresh()

    def on_next(self):
        if not self.ctl.csv_files:
            return self.info("Add at least one CSV file.")
        rows = []
        try:
            for p, c in self.ctl.csv_files:
                rows += read_csv(p, c)
        except Exception as e:
            return self.error(str(e))
        if not rows:
            return self.info("No tags found in the files.")
        self.ctl.show(PreviewWindow, rows)


# ---------------- Step 4a.2: preview ----------------
class PreviewWindow(StepWindow):
    step_title = "Preview"
    size = (780, 500)
    resizable_ = True

    STATUS_TEXT = {
        "new": "NEW",
        "in_set": "ALREADY THERE - skip",
        "link": "exists - will link",
        "dup": "DUPLICATE in file - skip",
        "checking": "checking…",
    }

    def __init__(self, ctl, rows):
        self.rows = rows
        self.status = ["checking"] * len(rows)
        super().__init__(ctl)

    def build(self):
        own = sum(1 for r in self.rows if r["group"])
        head = f"{len(self.rows)} row(s)  →  {self.groups_label()}"
        if own:
            head += f"\n{own} row(s) have their own 'group' column and go to that group."
        ttk.Label(self.body, text=head, justify="left").pack(anchor="w")
        self.v_summary = tk.StringVar(value="Checking against OMERO…")
        ttk.Label(self.body, textvariable=self.v_summary,
                  font=("TkDefaultFont", 9, "bold")).pack(anchor="w", pady=(4, 0))

        tf = ttk.Frame(self.body)
        tf.pack(fill="both", expand=True, pady=6)
        cols = ("status", "tag", "category", "description", "source")
        self.tv = ttk.Treeview(tf, columns=cols, show="headings")
        for c, w in zip(cols, (180, 220, 100, 160, 120)):
            self.tv.heading(c, text=c.capitalize())
            self.tv.column(c, width=w)
        self.tv.tag_configure("new", foreground="#1a7f37")
        self.tv.tag_configure("in_set", foreground="gray")
        self.tv.tag_configure("dup", foreground="gray")
        self.tv.tag_configure("link", foreground="#9a6700")
        self.tv.tag_configure("warn", foreground="#cf222e")
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tv.yview)
        self.tv.configure(yscrollcommand=sb.set)
        self.tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        of = ttk.Frame(self.body)
        of.pack(fill="x")
        self.v_hide = tk.BooleanVar(value=False)
        ttk.Checkbutton(of, text="Hide rows that will be skipped",
                        variable=self.v_hide, command=self.fill).pack(side="left")

        bf = ttk.Frame(self.body)
        bf.pack(fill="x", pady=(8, 0))
        self.btn(bf, "‹  Back", lambda: self.ctl.show(CsvFilesWindow), side="left")
        self.btn(bf, "Run for real", lambda: self.go(False), side="right")
        self.btn(bf, "Dry run (test)", lambda: self.go(True), side="right", padx=6)

        # duplicates inside the files (same tag + category, case-insensitive)
        seen = set()
        self.other = [False] * len(self.rows)
        self.detail = [""] * len(self.rows)
        for i, r in enumerate(self.rows):
            k = (norm_name(r["tag"]), r["category"], r["group"].lower())
            if k in seen:
                self.status[i] = "dup"
            seen.add(k)
        self.fill()
        self.after(50, self.check)

    def fill(self):
        self.tv.delete(*self.tv.get_children())
        for i, r in enumerate(self.rows):
            st = self.status[i]
            if self.v_hide.get() and st in ("in_set", "dup"):
                continue
            txt = self.STATUS_TEXT.get(st, st) + self.detail[i]
            tag = st
            if self.other[i]:
                txt += "  ⚠ other tag set"
                tag = "warn"
            self.tv.insert("", "end", values=(txt, r["tag"], r["category"],
                                              r["description"], r["source"]), tags=(tag,))

    def check(self):
        ctl, rows = self.ctl, self.rows
        targets = list(ctl.targets)
        todo = [i for i, st in enumerate(self.status) if st != "dup"]

        def job():
            conn = ctl.conn
            member_ids = {g.getId() for g in conn.getGroupsMemberOf()}
            cache_g, cache_t = {}, {}
            res = {}
            for i in todo:
                r = rows[i]
                if r["group"]:
                    if r["group"] not in cache_g:
                        cache_g[r["group"]] = resolve_group(conn, r["group"], member_ids,
                                                            lambda m: None)
                    gs = [cache_g[r["group"]]] if cache_g[r["group"]] else []
                else:
                    gs = targets
                out = []
                for g in gs:
                    if g.getId() not in cache_t:
                        cache_t[g.getId()] = GroupTags(conn, g, lambda m: None)
                    out.append(cache_t[g.getId()].classify(r))
                res[i] = out
            return res

        def done(res):
            if isinstance(res, Exception):
                self.v_summary.set("Could not check against OMERO: " + str(res))
                return
            for i, out in res.items():
                if not out:
                    self.status[i], self.detail[i] = "group not found", ""
                    continue
                kinds = [k for k, _, _ in out]
                self.other[i] = any(o for _, o, _ in out)
                spelled = {n for _, _, n in out if n and n != rows[i]["tag"]}
                if all(k == "in_set" for k in kinds):
                    self.status[i] = "in_set"
                elif all(k == "new" for k in kinds):
                    self.status[i] = "new"
                else:
                    self.status[i] = "link" if "link" in kinds else "new"
                n_in = kinds.count("in_set")
                self.detail[i] = (f" ({n_in}/{len(kinds)} groups already)"
                                  if 0 < n_in < len(kinds) else "")
                if spelled:
                    self.detail[i] += f"  as '{sorted(spelled)[0]}'"
            self.fill()
            c = defaultdict(int)
            for st in self.status:
                c[st] += 1
            parts = [f"{c['new']} new", f"{c['in_set']} already there (will be skipped)"]
            if c["link"]:
                parts.append(f"{c['link']} exist outside the tag set (will be linked)")
            if c["dup"]:
                parts.append(f"{c['dup']} duplicated in the file")
            if any(self.other):
                parts.append(f"{sum(self.other)} also in the other tag set ⚠")
            self.v_summary.set(" · ".join(parts))
            if c["in_set"] or c["dup"]:
                self.info("Heads up:\n\n" + "\n".join(parts)
                          + "\n\nRows already there are skipped automatically.")

        self.ctl.run_bg(job, done)

    def go(self, dry):
        if all(st in ("in_set", "dup") for st in self.status):
            return self.info("Everything in the file already exists. Nothing to do.")
        job = make_batch_job(self.ctl, self.rows)
        if not dry and not confirm_write(self, f"Load {len(self.rows)} tag row(s)."):
            return
        self.ctl.show(RunWindow, job, dry, f"{len(self.rows)} tag row(s) from CSV",
                      lambda: self.ctl.show(PreviewWindow, self.rows))


# ---------------- Step 4b: manual ----------------
class ManualWindow(StepWindow):
    step_title = "Add tags manually"
    size = (460, 440)
    resizable_ = True

    def build(self):
        ttk.Label(self.body, text=f"Target: {self.groups_label()}", foreground="gray").pack(anchor="w")
        cf = ttk.Frame(self.body)
        cf.pack(fill="x", pady=(8, 4))
        ttk.Label(cf, text="Category:").pack(side="left")
        self.v_cat = tk.StringVar(value="features")
        ttk.Combobox(cf, textvariable=self.v_cat, values=list(CATEGORIES),
                     state="readonly", width=14).pack(side="left", padx=4)

        ttk.Label(self.body, text="Tags (one per line or comma separated):").pack(anchor="w")
        self.txt = ScrolledText(self.body, height=10)
        self.txt.pack(fill="both", expand=True, pady=4)
        ttk.Label(self.body, text="Description (optional, for new tags):").pack(anchor="w")
        self.v_desc = tk.StringVar()
        ttk.Entry(self.body, textvariable=self.v_desc).pack(fill="x")

        bf = ttk.Frame(self.body)
        bf.pack(fill="x", pady=(10, 0))
        self.btn(bf, "‹  Back", lambda: self.ctl.show(MenuWindow), side="left")
        self.btn(bf, "Run for real", lambda: self.go(False), side="right")
        self.btn(bf, "Dry run (test)", lambda: self.go(True), side="right", padx=6)

    def go(self, dry):
        tags = parse_tag_text(self.txt.get("1.0", "end"))
        if not tags:
            return self.info("Type at least one tag.")
        cat, desc = self.v_cat.get(), self.v_desc.get().strip()
        rows = [{"tag": t, "description": desc, "category": cat,
                 "group": "", "source": "manual"} for t in tags]
        if not dry and not confirm_write(self, f"Add {len(tags)} tag(s) to '{CATEGORIES[cat][0]}'."):
            return
        self.ctl.show(RunWindow, make_batch_job(self.ctl, rows), dry,
                      f"{len(tags)} manual tag(s)", lambda: self.ctl.show(ManualWindow))


# ---------------- Step 4c: view ----------------
class ViewWindow(StepWindow):
    step_title = "Tags"
    size = (460, 540)
    resizable_ = True

    def build(self):
        self.v_status = tk.StringVar(value="Loading…")
        ttk.Label(self.body, textvariable=self.v_status, foreground="gray").pack(anchor="w")
        tf = ttk.Frame(self.body)
        tf.pack(fill="both", expand=True, pady=6)
        self.tv = ttk.Treeview(tf, show="tree")
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tv.yview)
        self.tv.configure(yscrollcommand=sb.set)
        self.tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        bf = ttk.Frame(self.body)
        bf.pack(fill="x")
        self.btn(bf, "‹  Back", lambda: self.ctl.show(MenuWindow), side="left")
        self.btn(bf, "Reload", self.load, side="right")
        self.after(50, self.load)

    def load(self):
        targets = list(self.ctl.targets)

        def job():
            return [(g.getName(), g.getId(), GroupTags(self.ctl.conn, g, lambda m: None).tree_data())
                    for g in targets]

        def done(res):
            if isinstance(res, Exception):
                self.v_status.set("")
                return self.error(str(res))
            self.tv.delete(*self.tv.get_children())
            for name, gid, data in res:
                total = sum(len(v) for v in data.values())
                g = self.tv.insert("", "end", text=f"{name}  (id {gid}) — {total} tag(s)", open=True)
                for ts, tags in data.items():
                    n = self.tv.insert(g, "end", text=f"{ts} ({len(tags)})",
                                       open=ts in ("Taxonomy", "Features", "Classification"))
                    for t in tags:
                        self.tv.insert(n, "end", text=t)
            self.v_status.set(f"{len(res)} group(s)")

        self.ctl.run_bg(job, done)


# ---------------- Step 4d: search species ----------------
class SearchWindow(StepWindow):
    step_title = "Search species"
    size = (860, 580)
    resizable_ = True

    def build(self):
        self.results = {}
        top = ttk.Frame(self.body)
        top.pack(fill="x")
        left = ttk.Frame(top)
        left.pack(side="left", fill="both", expand=True)
        ttk.Label(left, text="Species to search (one per line, or load a CSV):").pack(anchor="w")
        self.txt = ScrolledText(left, height=5)
        self.txt.pack(fill="x", pady=(2, 0))

        opts = ttk.Frame(top, padding=(12, 0, 0, 0))
        opts.pack(side="left", fill="y")
        self.btn(opts, "Load CSV…", self.on_load_csv, fill="x", pady=(16, 6))
        self.v_mode = tk.StringVar(value="exact")
        ttk.Radiobutton(opts, text="Exact name", value="exact", variable=self.v_mode).pack(anchor="w")
        ttk.Radiobutton(opts, text="Contains text", value="contains", variable=self.v_mode).pack(anchor="w")
        ttk.Separator(opts).pack(fill="x", pady=4)
        self.v_scope = tk.StringVar(value="all")
        ttk.Radiobutton(opts, text="All my groups", value="all", variable=self.v_scope).pack(anchor="w")
        ttk.Radiobutton(opts, text="Selected groups only", value="sel", variable=self.v_scope).pack(anchor="w")
        self.v_onlytax = tk.BooleanVar(value=False)
        ttk.Checkbutton(opts, text="Only inside 'Taxonomy'", variable=self.v_onlytax).pack(anchor="w", pady=(4, 0))

        sf = ttk.Frame(self.body)
        sf.pack(fill="x", pady=6)
        self.btn(sf, "Search", self.on_search, side="left")
        self.v_summary = tk.StringVar()
        ttk.Label(sf, textvariable=self.v_summary,
                  font=("TkDefaultFont", 9, "bold")).pack(side="left", padx=10)

        tf = ttk.Frame(self.body)
        tf.pack(fill="both", expand=True)
        cols = ("group", "tagset", "rois", "tag_id")
        self.tv = ttk.Treeview(tf, columns=cols, show="tree headings")
        self.tv.heading("#0", text="Species / tag found")
        self.tv.column("#0", width=300)
        for c, t, w in (("group", "Group", 180), ("tagset", "Tag set", 120),
                        ("rois", "ROIs using it", 100), ("tag_id", "Tag ID", 80)):
            self.tv.heading(c, text=t)
            self.tv.column(c, width=w, anchor="w" if c in ("group", "tagset") else "center")
        self.tv.tag_configure("none", foreground="#cf222e")
        self.tv.tag_configure("multi", foreground="#9a6700")
        self.tv.tag_configure("one", foreground="#1a7f37")
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tv.yview)
        self.tv.configure(yscrollcommand=sb.set)
        self.tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        bf = ttk.Frame(self.body)
        bf.pack(fill="x", pady=(8, 0))
        self.btn(bf, "‹  Back", lambda: self.ctl.show(MenuWindow), side="left")
        self.btn(bf, "Export results to CSV…", self.on_export, side="right")

    def on_load_csv(self):
        path = filedialog.askopenfilename(
            parent=self, title="CSV with species",
            initialdir=self.ctl.settings.get("last_dir", os.path.expanduser("~")),
            filetypes=[("CSV / text", "*.csv *.tsv *.txt"), ("All files", "*.*")])
        if not path:
            return
        try:
            rows = read_csv(path, "taxonomy")
        except Exception as e:
            return self.error(str(e))
        current = self.txt.get("1.0", "end").strip()
        names = "\n".join(r["tag"] for r in rows)
        self.txt.delete("1.0", "end")
        self.txt.insert("1.0", (current + "\n" + names).strip())

    def on_search(self):
        queries = []
        for line in self.txt.get("1.0", "end").splitlines():
            q = line.strip()
            if q and norm_name(q) not in {norm_name(x) for x in queries}:
                queries.append(q)
        if not queries:
            return self.info("Type or load at least one species.")
        mode, only_tax = self.v_mode.get(), self.v_onlytax.get()
        scope_sel = self.v_scope.get() == "sel"
        ctl = self.ctl
        targets = list(ctl.targets)
        self.v_summary.set("Searching…")

        def job():
            conn = ctl.conn
            groups = targets if scope_sel else [
                g for g in conn.getGroupsMemberOf() if g.getName() not in SYSTEM_GROUPS]
            qn = [(q, norm_name(q)) for q in queries]
            results = {q: [] for q in queries}
            for g in groups:
                gt = GroupTags(conn, g, lambda m: None)
                set_names = defaultdict(list)
                for ts in gt.tagsets.values():
                    for c in gt.children.get(ts.id.val, ()):
                        set_names[c].append(unwrap(ts.textValue))
                hits = []
                for key, lst in gt.tags.items():
                    for q, n in qn:
                        if (key == n) if mode == "exact" else (n in key):
                            for t in lst:
                                sets = set_names.get(t.id.val, [])
                                if only_tax and CATEGORIES["taxonomy"][0] not in sets:
                                    continue
                                hits.append((q, t, sets))
                counts = {}
                if hits:
                    try:
                        p = ParametersI()
                        p.addIds([t.id.val for _, t, _ in hits])
                        for row in gt.qs.projection(
                                "select l.child.id, count(l.id) from RoiAnnotationLink l "
                                "where l.child.id in (:ids) group by l.child.id", p, gt.ctx):
                            counts[unwrap(row[0])] = unwrap(row[1])
                    except Exception:
                        counts = None
                for q, t, sets in hits:
                    results[q].append({
                        "tag": unwrap(t.textValue), "group": g.getName(), "gid": g.getId(),
                        "tagset": ", ".join(sets) or "(none)", "tag_id": t.id.val,
                        "rois": "?" if counts is None else counts.get(t.id.val, 0)})
            return results, len(groups)

        def done(res):
            if isinstance(res, Exception):
                self.v_summary.set("")
                return self.error(str(res))
            self.results, n_groups = res
            self.tv.delete(*self.tv.get_children())
            n_none = n_multi = 0
            for q, hits in self.results.items():
                gnames = sorted({h["group"] for h in hits}, key=str.lower)
                if not hits:
                    n_none += 1
                    label, tag = f"{q}   —   NOT FOUND", "none"
                else:
                    label = f"{q}   —   in {len(gnames)} group(s)"
                    tag = "multi" if len(gnames) > 1 else "one"
                    n_multi += len(gnames) > 1
                parent = self.tv.insert("", "end", text=label, open=bool(hits), tags=(tag,),
                                        values=(", ".join(gnames), "", "", ""))
                for h in sorted(hits, key=lambda h: (h["group"].lower(), h["tag"].lower())):
                    self.tv.insert(parent, "end", text=h["tag"],
                                   values=(f"{h['group']} ({h['gid']})", h["tagset"],
                                           h["rois"], h["tag_id"]))
            total = len(self.results)
            self.v_summary.set(f"{total} searched in {n_groups} group(s) · "
                               f"{total - n_none} found · {n_multi} in more than one group · "
                               f"{n_none} not found")

        self.ctl.run_bg(job, done)

    def on_export(self):
        if not self.results:
            return self.info("Run a search first.")
        path = filedialog.asksaveasfilename(
            parent=self, title="Save results", defaultextension=".csv",
            initialdir=self.ctl.settings.get("last_dir", os.path.expanduser("~")),
            initialfile="species_search.csv", filetypes=[("CSV", "*.csv")])
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["query", "found_tag", "group", "group_id", "tag_set",
                        "tag_id", "rois_using_it", "n_groups"])
            for q, hits in self.results.items():
                n = len({h["gid"] for h in hits})
                if not hits:
                    w.writerow([q, "", "", "", "", "", "", 0])
                for h in hits:
                    w.writerow([q, h["tag"], h["group"], h["gid"], h["tagset"],
                                h["tag_id"], h["rois"], n])
        self.info(f"Saved:\n{path}")


# ---------------- Step 5: run / log ----------------
class RunWindow(StepWindow):
    step_title = "Running"
    size = (640, 420)
    resizable_ = True

    def __init__(self, ctl, job, dry, what, back):
        self.job, self.dry, self.what, self.back = job, dry, what, back
        super().__init__(ctl)

    def build(self):
        mode = "DRY RUN — nothing will be written" if self.dry else "WRITING TO OMERO"
        ttk.Label(self.body, text=f"{self.what}  →  {self.groups_label()}").pack(anchor="w")
        ttk.Label(self.body, text=mode, foreground="gray" if self.dry else "red",
                  font=("TkDefaultFont", 9, "bold")).pack(anchor="w")
        self.pb = ttk.Progressbar(self.body, mode="indeterminate")
        self.pb.pack(fill="x", pady=6)
        self.log = ScrolledText(self.body, height=14, font=("Consolas", 9))
        self.log.pack(fill="both", expand=True)

        bf = ttk.Frame(self.body)
        bf.pack(fill="x", pady=(8, 0))
        self.b_back = self.btn(bf, "‹  Back", self.back, side="left")
        self.b_menu = self.btn(bf, "Menu", lambda: self.ctl.show(MenuWindow), side="left", padx=6)
        if self.dry:
            self.b_real = self.btn(bf, "Looks good → run for real", self.run_real, side="right")

        self.ctl.log_sink = self._append
        self.pb.start(12)
        self.after(50, lambda: self.ctl.run_bg(lambda: self.job(self.dry), self._done))

    def _append(self, msg):
        if self.winfo_exists():
            self.log.insert("end", msg + "\n")
            self.log.see("end")

    def _done(self, res):
        if not self.winfo_exists():
            return
        self.pb.stop()
        self.pb.configure(mode="determinate", value=100)
        if isinstance(res, Exception):
            return self.error(str(res))
        if not isinstance(res, dict):
            return
        msg = (f"New: {res.get('created', 0)}   Linked: {res.get('linked', 0)}   "
               f"Already there (skipped): {res.get('already', 0)}")
        if res.get("duplicates"):
            msg += f"\nDuplicated in the file (ignored): {res['duplicates']}"
        sk = res.get("skipped", [])
        if sk:
            names = sorted({t for _, t, _ in sk}, key=str.lower)
            msg += "\n\nSkipped because they already existed:\n  " + "\n  ".join(names[:15])
            if len(names) > 15:
                msg += f"\n  … and {len(names) - 15} more (see log)"
        if self.dry:
            msg = "DRY RUN — nothing was written.\n\n" + msg
        self.info(msg)

    def run_real(self):
        if confirm_write(self, self.what + "."):
            self.ctl.show(RunWindow, self.job, False, self.what, self.back)

    def destroy(self):
        if self.ctl.log_sink == self._append:
            self.ctl.log_sink = None
        super().destroy()


# ---------------- jobs ----------------
def confirm_write(parent, what):
    return messagebox.askyesno(
        APP_TITLE, f"{what}\n\nThis WRITES to OMERO. Continue?", parent=parent)


def make_batch_job(ctl, rows):
    """Returns job(dry) that applies rows to ctl.targets (or each row's own group)."""
    targets = list(ctl.targets)

    def job(dry):
        conn, log = ctl.conn, ctl.log
        log(f"######## {'DRY RUN' if dry else 'WRITE'} ########")
        member_ids = {g.getId() for g in conn.getGroupsMemberOf()}
        plan, cache = {}, {}
        for r in rows:
            if r["group"]:
                if r["group"] not in cache:
                    cache[r["group"]] = resolve_group(conn, r["group"], member_ids, log)
                gs = [cache[r["group"]]] if cache[r["group"]] else []
            else:
                gs = targets
            for g in gs:
                plan.setdefault(g.getId(), (g, []))[1].append(r)
        if not plan:
            raise RuntimeError("No valid target groups")
        return run_writes(conn, plan.values(), dry, log)

    return job


if __name__ == "__main__":
    Controller().mainloop()
