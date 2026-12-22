import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, time, timezone
from pathlib import Path
from uuid import uuid4

from .providers import SyncError, caldav_repeat_start, graph_due_date, graph_timestamp, parse_ical
from .recurrence import GRAPH_CUSTOM, RepeatError, graph_repeat_rule, next_occurrence, repeat_due, repeat_pattern, shift_reminder


FIELDS = ("title", "notes", "due", "reminder", "priority", "completed", "recurrence")
RELATIONS = ("relation_uid", "parent_uid")
LIST_COLORS = ("Blue", "Green", "Purple", "Orange", "Light Blue", "Red", "Teal", "Gray")
DEFAULT_DUE_NOTIFICATION_TIME = "09:00"
TASK_BRANCH = """WITH RECURSIVE branch(id) AS (
    SELECT id FROM tasks WHERE id=?
    UNION
    SELECT tasks.id FROM tasks JOIN branch ON tasks.parent_id=branch.id
)"""


def new_id():
    return uuid4().hex


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Store:
    def __init__(self, path=None):
        state = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
        self.path = Path(path) if path else state / "cue/tasks.sqlite3"
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if path is None:
            # The default directory contains task titles, notes, and cached
            # provider responses, so it must remain private even if an older
            # installation created it with a permissive umask.
            self.path.parent.chmod(0o700)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        # mkdir/open modes are filtered by the umask and do not repair an
        # existing file. Enforce the intended mode on every startup.
        self.path.chmod(0o600)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
                    endpoint TEXT NOT NULL, username TEXT NOT NULL, message TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS lists (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, account_id TEXT REFERENCES accounts(id),
                    color INTEGER NOT NULL DEFAULT 0, remote_id TEXT, migration_key TEXT UNIQUE,
                    hidden INTEGER NOT NULL DEFAULT 0,
                    favorite INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(account_id, remote_id)
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, list_id TEXT NOT NULL REFERENCES lists(id),
                    title TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '', due TEXT,
                    reminder TEXT, priority INTEGER NOT NULL DEFAULT 0,
                    completed INTEGER NOT NULL DEFAULT 0, completed_at TEXT,
                    notified_for TEXT, snoozed_until TEXT, remote_id TEXT, remote_version TEXT,
                    raw TEXT, dirty INTEGER NOT NULL DEFAULT 0, deleted INTEGER NOT NULL DEFAULT 0,
                    revision INTEGER NOT NULL DEFAULT 0, sync_error TEXT, migration_key TEXT UNIQUE,
                    delete_conflict_version TEXT,
                    parent_id TEXT REFERENCES tasks(id) ON DELETE SET NULL, relation_uid TEXT, parent_uid TEXT,
                    checklist_version TEXT, checklist_checked_at REAL,
                    recurrence TEXT, sort_order INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(list_id, remote_id)
                );
                CREATE INDEX IF NOT EXISTS tasks_due ON tasks(due);
                CREATE INDEX IF NOT EXISTS tasks_list ON tasks(list_id);
                INSERT OR IGNORE INTO lists (id, name) SELECT 'inbox', 'Inbox'
                    WHERE NOT EXISTS (SELECT 1 FROM settings WHERE key='inbox-deleted');
            """)
            # Old Cue installations already have a tasks table.
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO settings (key, value)
                SELECT 'show-unscheduled-view', value FROM settings WHERE key='unscheduled-section'""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
            for name, definition in (
                ("parent_id", "TEXT REFERENCES tasks(id) ON DELETE SET NULL"),
                ("relation_uid", "TEXT"),
                ("parent_uid", "TEXT"),
                ("checklist_version", "TEXT"),
                ("checklist_checked_at", "REAL"),
                ("recurrence", "TEXT"),
                ("sort_order", "INTEGER NOT NULL DEFAULT 0"),
                ("delete_conflict_version", "TEXT"),
            ):
                if name not in columns:
                    db.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
                    if name == "sort_order":
                        db.execute("""UPDATE tasks AS current SET sort_order=(
                            SELECT COUNT(*)-1 FROM tasks AS earlier
                            WHERE earlier.parent_id=current.parent_id AND earlier.rowid<=current.rowid
                        ) WHERE current.parent_id IS NOT NULL""")
            db.execute("CREATE INDEX IF NOT EXISTS tasks_parent ON tasks(parent_id)")
            if "raw" in columns:
                self.update_cached_microsoft_due_dates(db)
                self.restore_cached_repeats(db, custom_only="recurrence" in columns)
            list_columns = {row["name"] for row in db.execute("PRAGMA table_info(lists)")}
            for name in ("hidden", "favorite"):
                if name not in list_columns:
                    db.execute(f"ALTER TABLE lists ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def update_cached_microsoft_due_dates(db):
        migration = "microsoft-mixed-due-dates-v3"
        if db.execute("SELECT 1 FROM settings WHERE key=?", (migration,)).fetchone():
            return
        due_date_versions = {row["key"] for row in db.execute("""SELECT key FROM settings
            WHERE key IN ('microsoft-local-due-dates-v1', 'microsoft-date-only-due-dates-v2')""")}
        used_local_dates = due_date_versions == {"microsoft-local-due-dates-v1"}
        rows = db.execute("""SELECT tasks.id, tasks.raw, tasks.due, tasks.dirty, tasks.recurrence FROM tasks
            JOIN lists ON lists.id=tasks.list_id JOIN accounts ON accounts.id=lists.account_id
            WHERE accounts.kind='microsoft' AND tasks.deleted=0 AND tasks.raw IS NOT NULL AND tasks.due IS NOT NULL""")
        for task in rows:
            try:
                raw = json.loads(task["raw"])
            except ValueError:
                continue
            original = raw.get("dueDateTime") if isinstance(raw, dict) else None
            due = graph_due_date(original)
            if not due or due == task["due"]:
                continue
            if task["dirty"]:
                # Only migrate a pending task's date if it still matches the
                # server date as interpreted by the version that cached it.
                value = graph_timestamp(original)
                if used_local_dates and value.tzinfo and len(original["dateTime"]) > 10:
                    value = value.astimezone()
                if task["due"] != value.date().isoformat():
                    continue
            rule = task["recurrence"]
            if not task["dirty"] or rule == graph_repeat_rule(raw.get("recurrence"), task["due"]):
                rule = graph_repeat_rule(raw.get("recurrence"), due)
            db.execute("UPDATE tasks SET due=?, recurrence=? WHERE id=?", (due, rule, task["id"]))
        db.execute("INSERT INTO settings (key, value) VALUES (?, 'true')", (migration,))

    @staticmethod
    def restore_cached_repeats(db, *, custom_only=False):
        rows = db.execute("""SELECT tasks.id, tasks.raw, tasks.due, tasks.recurrence, accounts.kind FROM tasks
            JOIN lists ON lists.id=tasks.list_id JOIN accounts ON accounts.id=lists.account_id
            WHERE tasks.raw IS NOT NULL AND (?=0 OR tasks.recurrence=?)""", (int(custom_only), GRAPH_CUSTOM)).fetchall()
        for task in rows:
            try:
                if task["kind"] == "microsoft":
                    raw = json.loads(task["raw"])
                    rule = graph_repeat_rule(raw.get("recurrence"), task["due"]) if isinstance(raw, dict) else None
                else:
                    rule = parse_ical(task["raw"], "", "")["recurrence"]
            except (SyncError, TypeError, ValueError):
                continue
            if rule and rule != task["recurrence"]:
                db.execute("UPDATE tasks SET recurrence=? WHERE id=?", (rule, task["id"]))

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def query(self, sql, args=()):
        with self.db() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def setting(self, key, default=None):
        rows = self.query("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def set_setting(self, key, value):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))

    def accounts(self):
        return self.query("SELECT * FROM accounts ORDER BY name")

    def account_message(self, account_id, message):
        with self.db() as db:
            db.execute("UPDATE accounts SET message=? WHERE id=?", (message, account_id))

    def add_account(self, account_id, kind, name, endpoint, username):
        with self.db() as db:
            db.execute("INSERT INTO accounts VALUES (?,?,?,?,?,?)",
                       (account_id, kind, name, endpoint, username, "Waiting to sync"))

    def remove_account(self, account_id, *, keep_local):
        account_lists = "SELECT id FROM lists WHERE account_id=?"
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if keep_local:
                db.execute(f"DELETE FROM tasks WHERE list_id IN ({account_lists}) AND deleted=1", (account_id,))
                db.execute(f"""UPDATE tasks SET remote_id=NULL, remote_version=NULL,
                    dirty=0, sync_error=NULL, delete_conflict_version=NULL,
                    relation_uid=NULL, parent_uid=NULL, migration_key=NULL,
                    checklist_version=NULL, checklist_checked_at=NULL
                    WHERE list_id IN ({account_lists})""", (account_id,))
                db.execute("UPDATE lists SET account_id=NULL, remote_id=NULL, migration_key=NULL WHERE account_id=?",
                           (account_id,))
            else:
                db.execute(f"DELETE FROM tasks WHERE list_id IN ({account_lists})", (account_id,))
                db.execute("DELETE FROM lists WHERE account_id=?", (account_id,))
            db.execute("DELETE FROM accounts WHERE id=?", (account_id,))

    def lists(self, account_id=None):
        sql = "SELECT * FROM lists"
        if account_id is None:
            return self.query(sql + " ORDER BY id!='inbox', name COLLATE NOCASE")
        return self.query(sql + " WHERE account_id=? ORDER BY name COLLATE NOCASE", (account_id,))

    def add_list(self, name):
        list_id = new_id()
        with self.db() as db:
            color = db.execute("SELECT COUNT(*) FROM lists").fetchone()[0] % len(LIST_COLORS)
            db.execute("INSERT INTO lists(id, name, color) VALUES (?,?,?)", (list_id, name, color))
        return list_id

    def list(self, list_id):
        rows = self.query("SELECT * FROM lists WHERE id=?", (list_id,))
        return rows[0] if rows else None

    def delete_list(self, list_id):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM tasks WHERE list_id=?", (list_id,))
            removed = db.execute("DELETE FROM lists WHERE id=?", (list_id,)).rowcount
            if removed and list_id == "inbox":
                db.execute("INSERT OR IGNORE INTO settings VALUES ('inbox-deleted', 'true')")

    def set_list_color(self, list_id, color):
        if color not in range(len(LIST_COLORS)):
            raise ValueError("Invalid list color")
        with self.db() as db:
            db.execute("UPDATE lists SET color=? WHERE id=?", (color, list_id))

    def set_list_hidden(self, list_id, hidden):
        with self.db() as db:
            db.execute("UPDATE lists SET hidden=? WHERE id=?", (int(hidden), list_id))

    def set_list_favorite(self, list_id, favorite):
        with self.db() as db:
            db.execute("UPDATE lists SET favorite=? WHERE id=?", (int(favorite), list_id))

    def upsert_remote_list(self, account_id, href, name):
        with self.db() as db:
            color = db.execute("SELECT COUNT(*) FROM lists").fetchone()[0] % len(LIST_COLORS)
            db.execute("""INSERT INTO lists(id,name,account_id,color,remote_id) VALUES (?,?,?,?,?)
                ON CONFLICT(account_id,remote_id) DO UPDATE SET name=excluded.name""",
                       (new_id(), name, account_id, color, href))
            return db.execute("SELECT id FROM lists WHERE account_id=? AND remote_id=?",
                              (account_id, href)).fetchone()[0]

    def tasks(self):
        return self.query("""SELECT tasks.*, lists.name AS list_name, lists.account_id, lists.color AS list_color,
            accounts.kind AS account_kind
            FROM tasks JOIN lists ON lists.id=tasks.list_id
            LEFT JOIN accounts ON accounts.id=lists.account_id WHERE deleted=0
            ORDER BY completed, completed_at DESC, due IS NULL, due,
                COALESCE(NULLIF(priority, 0), 5), title COLLATE NOCASE""")

    def task(self, task_id):
        rows = self.query("""SELECT tasks.*, lists.name AS list_name, lists.account_id,
            lists.color AS list_color, accounts.kind AS account_kind FROM tasks
            JOIN lists ON lists.id=tasks.list_id LEFT JOIN accounts ON accounts.id=lists.account_id
            WHERE tasks.id=? AND tasks.deleted=0""", (task_id,))
        return rows[0] if rows else None

    def add_task(self, list_id, title, due=None):
        task_id = new_id()
        with self.db() as db:
            db.execute("""INSERT INTO tasks(id,list_id,title,due,dirty)
                SELECT ?,id,?,?,account_id IS NOT NULL FROM lists WHERE id=?""",
                       (task_id, title, due, list_id))
        return task_id

    def add_subtask(self, parent_id, title):
        task_id = new_id()
        with self.db() as db:
            row = db.execute("""INSERT INTO tasks(id,list_id,parent_id,title,dirty,sort_order)
                SELECT ?,tasks.list_id,tasks.id,?,lists.account_id IS NOT NULL,
                    COALESCE((SELECT MAX(child.sort_order)+1 FROM tasks AS child
                              WHERE child.parent_id=tasks.id), 0)
                FROM tasks
                JOIN lists ON lists.id=tasks.list_id LEFT JOIN accounts ON accounts.id=lists.account_id
                WHERE tasks.id=? AND tasks.deleted=0
                AND (accounts.kind IS NOT 'microsoft' OR (tasks.parent_id IS NULL AND tasks.parent_uid IS NULL))""",
                             (task_id, title, parent_id))
            return task_id if row.rowcount else None

    def move_subtask(self, task_id, target_id, *, after=False):
        """Move one sibling beside another without creating a remote task edit."""
        with self.db() as db:
            rows = db.execute("""SELECT id,parent_id FROM tasks WHERE id IN (?,?)
                AND deleted=0""", (task_id, target_id)).fetchall()
            by_id = {row["id"]: row for row in rows}
            source = by_id.get(task_id)
            target = by_id.get(target_id)
            if (not source or not target or not source["parent_id"]
                    or source["parent_id"] != target["parent_id"]):
                return False
            siblings = [row["id"] for row in db.execute("""SELECT id FROM tasks
                WHERE parent_id=? AND deleted=0 ORDER BY sort_order,rowid""", (source["parent_id"],))]
            siblings.remove(task_id)
            position = siblings.index(target_id) + int(after)
            siblings.insert(position, task_id)
            db.executemany("UPDATE tasks SET sort_order=? WHERE id=?",
                           [(position, sibling) for position, sibling in enumerate(siblings)])
            return True

    def move_task(self, task_id, target_list_id):
        """Move a task branch between local lists or one cloud account.

        Providers do not expose one portable move operation.  A task that has
        already been uploaded is therefore recreated in the destination while
        a private tombstone remains in the source list until its remote copy is
        deleted.  Direct moves between two different cloud accounts are left
        to the explicit migration workflow.
        """
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("""SELECT tasks.*, lists.account_id FROM tasks
                JOIN lists ON lists.id=tasks.list_id
                WHERE tasks.id=? AND tasks.deleted=0""", (task_id,)).fetchone()
            target = db.execute("SELECT id,account_id FROM lists WHERE id=?", (target_list_id,)).fetchone()
            if not current or not target or current["list_id"] == target_list_id:
                return False
            if current["parent_id"] or current["parent_uid"]:
                raise ValueError("Move the parent task to change this subtask’s list.")
            source_account = current["account_id"]
            target_account = target["account_id"]
            if source_account and target_account and source_account != target_account:
                raise ValueError("Tasks can’t yet be moved between cloud accounts.")

            branch = db.execute(TASK_BRANCH + """SELECT tasks.* FROM tasks JOIN branch USING(id)
                WHERE tasks.deleted=0 ORDER BY tasks.parent_id IS NOT NULL, tasks.sort_order, tasks.rowid""",
                                (task_id,)).fetchall()

            branch_ids = tuple(row["id"] for row in branch)
            placeholders = ",".join("?" for _ in branch_ids)
            db.execute(f"""UPDATE tasks SET list_id=?, remote_id=NULL, remote_version=NULL,
                raw=NULL, dirty=?, sync_error=NULL, migration_key=NULL,
                delete_conflict_version=NULL, relation_uid=NULL, parent_uid=NULL,
                checklist_version=NULL, checklist_checked_at=NULL, revision=revision+1
                WHERE id IN ({placeholders})""",
                       (target_list_id, int(target_account is not None), *branch_ids))

            # Keep source-list deletion records for items which already exist
            # remotely.  Their parent links preserve child-before-parent
            # deletion ordering during the next sync.
            tombstones = {row["id"]: new_id() for row in branch if row["remote_id"]}
            columns = [row["name"] for row in db.execute("PRAGMA table_info(tasks)")]
            for row in branch:
                tombstone_id = tombstones.get(row["id"])
                if tombstone_id is None:
                    continue
                values = dict(row)
                values.update(id=tombstone_id, deleted=1, dirty=1, sync_error=None,
                              migration_key=None, delete_conflict_version=None)
                # Set this after every tombstone exists to satisfy the parent
                # foreign key regardless of branch ordering.
                values["parent_id"] = None
                placeholders = ",".join("?" for _ in columns)
                db.execute(f"INSERT INTO tasks ({','.join(columns)}) VALUES ({placeholders})",
                           [values[name] for name in columns])
            db.executemany("UPDATE tasks SET parent_id=? WHERE id=?", [
                (tombstones.get(row["parent_id"]), tombstones[row["id"]])
                for row in branch if row["id"] in tombstones and row["parent_id"] in tombstones
            ])
            return True

    def edit_task(self, task_id, changes):
        if set(changes) - set(FIELDS):
            raise ValueError("Unknown task field")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("""SELECT tasks.*, accounts.kind AS account_kind FROM tasks
                JOIN lists ON lists.id=tasks.list_id LEFT JOIN accounts ON accounts.id=lists.account_id
                WHERE tasks.id=? AND tasks.deleted=0""", (task_id,)).fetchone()
            if not current:
                return
            updates = {key: value for key, value in changes.items() if current[key] != value}
            if not updates:
                return
            rule = updates.get("recurrence", current["recurrence"])
            due = updates.get("due", current["due"])
            caldav = current["account_kind"] in ("caldav", "tasksorg")
            if "recurrence" in updates and rule is not None and repeat_pattern(rule) is None:
                raise RepeatError("Choose a supported repeat pattern.")
            if caldav and ("recurrence" in updates or rule and "due" in updates):
                caldav_repeat_start(current["raw"], due)
            if rule and ("recurrence" in updates or "due" in updates):
                due = repeat_due(rule, due)
                updates["due"] = due
            if updates.get("completed") and rule and current["account_kind"] != "microsoft":
                start = caldav_repeat_start(current["raw"], due) if caldav else None
                next_due, next_rule = next_occurrence(rule, due, start)
                updates["recurrence"] = next_rule
                if next_due:
                    days = (date.fromisoformat(next_due) - date.fromisoformat(due)).days
                    reminder = updates.get("reminder", current["reminder"])
                    updates.update(completed=0, due=next_due, reminder=shift_reminder(reminder, days))
            if "completed" in updates:
                updates["completed_at"] = utc_now() if updates["completed"] else None
            if ("reminder" in updates or "completed" in updates
                    or ("due" in updates and due != current["due"] and not current["reminder"])):
                updates.update(notified_for=None, snoozed_until=None)
            fields = ", ".join(f"{key}=?" for key in updates)
            db.execute(f"""UPDATE tasks SET {fields}, revision=revision+1, sync_error=NULL,
                dirty=EXISTS(SELECT 1 FROM lists WHERE id=list_id AND account_id IS NOT NULL)
                WHERE id=?""", (*updates.values(), task_id))

    def delete_task(self, task_id):
        with self.db() as db:
            db.execute(TASK_BRANCH + """UPDATE tasks SET deleted=1, dirty=1, revision=revision+1
                WHERE id IN (SELECT id FROM branch) AND deleted=0
                    AND EXISTS(SELECT 1 FROM lists WHERE id=list_id AND account_id IS NOT NULL)""",
                       (task_id,))
            db.execute(TASK_BRANCH + "DELETE FROM tasks WHERE id IN (SELECT id FROM branch) AND deleted=0",
                       (task_id,))

    def descendant_count(self, task_id):
        return self.query(TASK_BRANCH + """SELECT count(*) AS total FROM branch JOIN tasks USING(id)
            WHERE deleted=0 AND id!=?""", (task_id, task_id))[0]["total"]

    def waiting_children(self, task_id):
        return bool(self.query("SELECT 1 FROM tasks WHERE parent_id=? AND deleted=1 LIMIT 1", (task_id,)))

    def pending(self, list_id):
        rows = self.query("SELECT * FROM tasks WHERE list_id=?", (list_id,))
        parents = {row["id"]: row["parent_id"] for row in rows}

        def order(row):
            depth = 0
            parent_id = row["parent_id"]
            while parent_id:
                depth += 1
                parent_id = parents.get(parent_id)
            return (-depth - 1) if row["deleted"] else depth

        return sorted((row for row in rows if row["dirty"]), key=order)

    def sync_parent(self, task_id):
        rows = self.query("SELECT id, remote_id, relation_uid, deleted FROM tasks WHERE id=?", (task_id,))
        return rows[0] if rows else None

    def sync_error(self, task_id, message):
        with self.db() as db:
            db.execute("UPDATE tasks SET sync_error=? WHERE id=?", (message, task_id))

    def has_task_sync_errors(self):
        return bool(self.query("""SELECT 1 FROM tasks JOIN lists ON lists.id=tasks.list_id
            WHERE tasks.dirty=1 AND tasks.sync_error IS NOT NULL AND lists.account_id IS NOT NULL
            LIMIT 1"""))

    def record_delete_conflict(self, task, remote_version, message):
        with self.db() as db:
            db.execute("""UPDATE tasks SET delete_conflict_version=?, sync_error=?
                WHERE id=? AND deleted=1 AND revision=?""",
                       (remote_version, message, task["id"], task["revision"]))

    def delete_conflicts(self):
        return self.query("""SELECT tasks.id, tasks.title, tasks.revision, tasks.delete_conflict_version,
                lists.name AS list_name
            FROM tasks JOIN lists ON lists.id=tasks.list_id
            WHERE tasks.deleted=1 AND tasks.delete_conflict_version IS NOT NULL
            ORDER BY list_name COLLATE NOCASE, tasks.title COLLATE NOCASE""")

    def resolve_delete_conflict(self, task, *, delete):
        version = task["delete_conflict_version"]
        if delete and not version:
            return False
        with self.db() as db:
            result = db.execute("""UPDATE tasks SET deleted=?, dirty=?, remote_version=?,
                revision=revision+1, sync_error=NULL, delete_conflict_version=NULL,
                checklist_checked_at=NULL
                WHERE id=? AND deleted=1 AND revision=? AND delete_conflict_version=?""",
                                (int(delete), int(delete), version, task["id"], task["revision"], version))
            if result.rowcount and not delete:
                db.execute("""UPDATE tasks SET checklist_checked_at=NULL WHERE
                    id=(SELECT parent_id FROM tasks WHERE id=?)""", (task["id"],))
            return bool(result.rowcount)

    def note_upload(self, task, remote=None):
        with self.db() as db:
            if remote is None:
                db.execute("DELETE FROM tasks WHERE id=? AND revision=? AND deleted=1",
                           (task["id"], task["revision"]))
            else:
                db.execute("""UPDATE tasks SET remote_id=?, remote_version=?, raw=?, relation_uid=?, parent_uid=?,
                    dirty=CASE WHEN revision=? THEN 0 ELSE dirty END, sync_error=NULL WHERE id=?""",
                           (remote["remote_id"], remote["remote_version"], remote["raw"],
                            remote.get("relation_uid"), remote.get("parent_uid"),
                            task["revision"], task["id"]))

    def cached_checklists(self, list_id, since):
        rows = self.query("""SELECT remote_id, parent_uid, raw, checklist_version, checklist_checked_at
            FROM tasks WHERE list_id=? AND remote_id IS NOT NULL""", (list_id,))
        cached = {row["remote_id"]: (row["checklist_version"], []) for row in rows
                  if row["checklist_checked_at"] is not None and row["checklist_checked_at"] >= since}
        for row in rows:
            if row["parent_uid"] in cached and row["raw"]:
                cached[row["parent_uid"]][1].append(row["raw"])
        return cached

    def reconcile(self, list_id, remote_tasks, *, complete=True, checked_parents=None):
        with self.db() as db:
            old = {row["remote_id"]: row for row in db.execute(
                """SELECT tasks.*, accounts.kind AS account_kind FROM tasks
                JOIN lists ON lists.id=tasks.list_id LEFT JOIN accounts ON accounts.id=lists.account_id
                WHERE tasks.list_id=? AND tasks.remote_id IS NOT NULL""", (list_id,))}
            next_order = {row["parent_uid"]: row["next_order"] for row in db.execute("""
                SELECT parent_uid,MAX(sort_order)+1 AS next_order FROM tasks
                WHERE list_id=? AND parent_uid IS NOT NULL GROUP BY parent_uid""", (list_id,))}
            for remote in remote_tasks:
                prior = old.pop(remote["remote_id"], None)
                if prior and prior["dirty"]:
                    continue
                # Graph's normal importance represents both None and Medium in Cue.
                if (prior and prior["account_kind"] == "microsoft" and prior["priority"] == 5
                        and remote["priority"] == 0 and not remote.get("parent_uid")):
                    remote = dict(remote, priority=5)
                if prior and all(prior[field] == remote.get(field)
                                 for field in ("remote_version", "raw", "completed_at", *RELATIONS, *FIELDS)):
                    continue
                values = [remote.get(field) for field in FIELDS]
                relations = [remote.get(field) for field in RELATIONS]
                if prior:
                    same_reminder = (prior["reminder"] == remote["reminder"] and not remote["completed"]
                                     and (remote["reminder"] or prior["due"] == remote["due"]))
                    db.execute("""UPDATE tasks SET title=?,notes=?,due=?,reminder=?,priority=?,
                        completed=?,recurrence=?,completed_at=?,remote_version=?,raw=?,notified_for=?,snoozed_until=?,
                        relation_uid=?,parent_uid=?
                        WHERE id=? AND dirty=0""",
                               (*values, remote.get("completed_at"), remote["remote_version"], remote["raw"],
                                prior["notified_for"] if same_reminder else None,
                                prior["snoozed_until"] if same_reminder else None, *relations, prior["id"]))
                else:
                    parent_uid = remote.get("parent_uid")
                    sort_order = next_order.get(parent_uid, 0) if parent_uid else 0
                    if parent_uid:
                        next_order[parent_uid] = sort_order + 1
                    db.execute("""INSERT INTO tasks(id,list_id,title,notes,due,reminder,priority,completed,
                        recurrence,completed_at,remote_id,remote_version,raw,relation_uid,parent_uid,sort_order)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                               (new_id(), list_id, *values, remote.get("completed_at"),
                                remote["remote_id"], remote["remote_version"], remote["raw"], *relations,
                                sort_order))
            db.executemany("DELETE FROM tasks WHERE id=? AND dirty=0",
                           [(row["id"],) for row in old.values() if not row["dirty"]
                            and (complete or checked_parents and row["parent_uid"] in checked_parents)])
            if checked_parents:
                checked_at = datetime.now(timezone.utc).timestamp()
                db.executemany("UPDATE tasks SET checklist_version=?, checklist_checked_at=? WHERE list_id=? AND remote_id=?",
                               [(version, checked_at, list_id, uid) for uid, version in checked_parents.items()])
            self.link_remote_tasks(db, list_id)

    @staticmethod
    def link_remote_tasks(db, list_id):
        rows = list(db.execute("""SELECT id,parent_id,relation_uid,parent_uid,remote_id,dirty,deleted
            FROM tasks WHERE list_id=?""", (list_id,)))
        by_uid = {}
        for row in rows:
            uid = row["relation_uid"]
            if uid and not row["deleted"]:
                by_uid[uid] = row["id"] if uid not in by_uid else None
        clean = {row["id"]: row for row in rows if row["remote_id"] and not row["dirty"]}
        parents = {row["id"]: (by_uid.get(row["parent_uid"]) if row["id"] in clean else row["parent_id"])
                   for row in rows}
        visited = set()
        for task_id in parents:
            chain = {}
            cursor = task_id
            while cursor and cursor not in visited and cursor not in chain:
                chain[cursor] = len(chain)
                cursor = parents.get(cursor)
            if cursor in chain:
                for member, position in chain.items():
                    if position >= chain[cursor] and member in clean:
                        parents[member] = None
            visited.update(chain)
        db.executemany("UPDATE tasks SET parent_id=? WHERE id=?",
                       [(parents[key], key) for key, row in clean.items() if parents[key] != row["parent_id"]])

    def _reminders(self, *, pending=False, now=None):
        now = now or datetime.now(timezone.utc)
        today = now.astimezone().date()
        due_at = None
        if self.setting("notify-on-due-date", False):
            default_time = self.setting("due-date-notification-time", DEFAULT_DUE_NOTIFICATION_TIME)
            due_at = datetime.combine(today, time.fromisoformat(default_time)).astimezone(timezone.utc)
        columns = "*" if pending else "id, list_id"
        unsent = " AND notified_for IS NOT notification_key" if pending else ""
        return self.query(f"""WITH candidates AS (
            SELECT tasks.*,
                COALESCE(snoozed_until, reminder, :due_at) AS notification_at,
                COALESCE(snoozed_until, reminder, 'due:' || due) AS notification_key
            FROM tasks WHERE deleted=0 AND completed=0
                AND (reminder IS NOT NULL OR (:due_at IS NOT NULL AND
                    (due=:today OR (due<:today AND snoozed_until IS NOT NULL))))
        ) SELECT {columns} FROM candidates
            WHERE notification_at<=:now{unsent} ORDER BY notification_at""",
                          {"due_at": due_at.isoformat(timespec="seconds") if due_at else None,
                           "today": today.isoformat(),
                           "now": now.astimezone(timezone.utc).isoformat(timespec="seconds")})

    def due_reminders(self, *, now=None):
        return self._reminders(pending=True, now=now)

    def record_notification(self, task):
        with self.db() as db:
            db.execute("""UPDATE tasks SET notified_for=? WHERE id=?
                AND deleted=0 AND completed=0 AND reminder IS ? AND snoozed_until IS ?
                AND (reminder IS NOT NULL OR due IS ?)""",
                       (task["notification_key"], task["id"], task["reminder"],
                        task["snoozed_until"], task["due"]))

    def snooze(self, task_id, until):
        with self.db() as db:
            db.execute("UPDATE tasks SET snoozed_until=?,notified_for=NULL WHERE id=? AND deleted=0",
                       (until, task_id))

    def active_reminders(self, *, now=None):
        return self._reminders(now=now)

    def migration_tasks(self, source_id):
        return self.query("""SELECT tasks.*, lists.name AS list_name FROM tasks
            JOIN lists ON lists.id=tasks.list_id WHERE account_id=? AND deleted=0
            ORDER BY lists.name, tasks.title""", (source_id,))

    def queue_migration(self, source_id, target_list_id):
        with self.db() as db:
            rows = db.execute("""SELECT tasks.*, lists.name AS source_list FROM tasks JOIN lists
                ON lists.id=tasks.list_id WHERE account_id=? AND deleted=0""", (source_id,)).fetchall()
            copies = {}
            added = []
            for source in rows:
                key = f"{source['id']}:{target_list_id}"
                copy_id = new_id()
                result = db.execute("""INSERT INTO tasks
                    (id,list_id,title,notes,due,reminder,priority,completed,completed_at,dirty,migration_key,sort_order)
                    VALUES (?,?,?,?,?,?,?,?,?,1,?,?) ON CONFLICT(migration_key) DO NOTHING""",
                                    (copy_id, target_list_id, source["title"], source["notes"],
                                     source["due"], source["reminder"], source["priority"],
                                     source["completed"], source["completed_at"], key, source["sort_order"]))
                if result.rowcount:
                    added.append((copy_id, source["parent_id"]))
                else:
                    copy_id = db.execute("SELECT id FROM tasks WHERE migration_key=?", (key,)).fetchone()[0]
                copies[source["id"]] = copy_id
            db.executemany("UPDATE tasks SET parent_id=? WHERE id=?",
                           [(copies[parent], key) for key, parent in added if parent in copies])
            return len(added)
