import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing, contextmanager
from datetime import date, datetime, time as wall_time, timedelta, timezone
from pathlib import Path
from threading import Event
from time import time, tzset
from types import SimpleNamespace
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from cue import online_accounts
from cue.providers import CalDAV, Microsoft, ResponseError, SyncError, SyncStopped, graph_checklist, graph_fields, graph_task
from cue.providers import parse_ical, render_ical
from cue.recurrence import GRAPH_CUSTOM, WEEKDAYS, graph_repeat, next_occurrence
from cue.store import Store
from cue.sync import check_microsoft_access, make_provider, sync_account, sync_list, sync_retry_at, verify_migration
from cue.sync_log import LOG, PrivateLogHandler, configure_sync_log
from cue.window import Window, set_spinner_active, task_due_counts


ICS = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VTODO
UID:server-task
SUMMARY:Train tickets
DESCRIPTION:Notes\\, preserved
DUE;VALUE=DATE:20261208
X-EXAMPLE-METADATA:keep
PRIORITY:1
BEGIN:VALARM
ACTION:DISPLAY
TRIGGER;VALUE=DATE-TIME:20261208T090000Z
END:VALARM
END:VTODO
END:VCALENDAR
"""


def task(raw=ICS):
    return parse_ical(raw, "https://example.test/tasks/server-task.ics", '"1"')


@contextmanager
def local_timezone(zone):
    try:
        with patch.dict("os.environ", {"TZ": zone}):
            tzset()
            yield
    finally:
        tzset()


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "tasks.sqlite3")

    def test_existing_database_permissions_are_repaired(self):
        self.store.path.chmod(0o666)

        Store(self.store.path)

        self.assertEqual(stat.S_IMODE(self.store.path.stat().st_mode), 0o600)

    def test_spinner_state_is_only_changed_at_activity_boundaries(self):
        spinner = Mock()
        spinner.get_spinning.return_value = True

        set_spinner_active(spinner, True)
        spinner.set_spinning.assert_not_called()

        set_spinner_active(spinner, False)
        spinner.set_spinning.assert_called_once_with(False)

    def test_sidebar_due_counts_skip_completed_and_unscheduled_tasks(self):
        tasks = [
            {"due": "2026-12-08", "completed": False},
            {"due": "2026-12-09", "completed": False},
            {"due": "2026-12-09", "completed": False},
            {"due": "2026-12-09", "completed": True},
            {"due": "2026-12-10", "completed": False},
            {"due": None, "completed": False},
        ]

        self.assertEqual(task_due_counts(tasks, "2026-12-09"), (2, 1))

    def test_list_tasks_are_grouped_by_upcoming_calendar_period(self):
        class FixedDate(date):
            @classmethod
            def today(cls):
                return cls(2026, 12, 9)

        def item(title, due=None, completed=False, completed_at=None):
            return {"title": title, "due": due, "completed": completed,
                    "completed_at": completed_at}

        tasks = [
            item("Overdue", "2026-12-08"),
            item("Today", "2026-12-09"),
            item("Week", "2026-12-13"),
            item("Month", "2026-12-20"),
            item("Next month", "2027-01-15"),
            item("Later", "2027-02-01"),
            item("Unscheduled"),
            item("Done earlier", None, True, "2026-12-08T10:00:00+00:00"),
            item("Done recently", "2026-12-09", True, "2026-12-09T10:00:00+00:00"),
        ]
        window = SimpleNamespace(store=Mock())
        window.store.setting.return_value = True

        with patch("cue.window.date", FixedDate):
            groups = Window.task_sections(window, tasks, group_overdue=True,
                                          group_due_today=True, group_future=True)

        self.assertEqual([(heading, [task["title"] for task in section])
                          for heading, section in groups], [
            ("Overdue", ["Overdue"]),
            ("Due Today", ["Today"]),
            ("This week", ["Week"]),
            ("This month", ["Month"]),
            ("Later", ["Unscheduled", "Next month", "Later"]),
            ("Completed", ["Done recently", "Done earlier"]),
        ])

    def test_completed_tasks_are_loaded_with_most_recent_first(self):
        earlier = self.store.add_task("inbox", "Done earlier")
        recent = self.store.add_task("inbox", "Done recently")
        self.store.edit_task(earlier, {"completed": 1})
        self.store.edit_task(recent, {"completed": 1})
        with self.store.db() as db:
            db.execute("UPDATE tasks SET completed_at=? WHERE id=?",
                       ("2026-12-08T10:00:00+00:00", earlier))
            db.execute("UPDATE tasks SET completed_at=? WHERE id=?",
                       ("2026-12-09T10:00:00+00:00", recent))

        completed = [task["title"] for task in self.store.tasks() if task["completed"]]

        self.assertEqual(completed, ["Done recently", "Done earlier"])

    def test_list_unscheduled_tasks_can_sort_last_in_later(self):
        class FixedDate(date):
            @classmethod
            def today(cls):
                return cls(2026, 12, 9)

        tasks = [
            {"title": "Unscheduled", "due": None, "completed": False},
            {"title": "Week", "due": "2026-12-13", "completed": False},
            {"title": "Later", "due": "2027-01-15", "completed": False},
        ]
        window = SimpleNamespace(store=Mock())
        window.store.setting.side_effect = lambda key, default: (
            False if key == "unscheduled-first" else default)

        with patch("cue.window.date", FixedDate):
            groups = Window.task_sections(window, tasks, group_future=True)

        self.assertEqual([(heading, [task["title"] for task in section])
                          for heading, section in groups if section], [
            ("This week", ["Week"]),
            ("Later", ["Later", "Unscheduled"]),
        ])

    def test_list_week_and_month_groups_can_be_disabled(self):
        class FixedDate(date):
            @classmethod
            def today(cls):
                return cls(2026, 12, 9)

        tasks = [
            {"title": "Today", "due": "2026-12-09", "completed": False},
            {"title": "Unscheduled", "due": None, "completed": False},
            {"title": "Week", "due": "2026-12-13", "completed": False},
            {"title": "Month", "due": "2026-12-20", "completed": False},
            {"title": "Later", "due": "2027-01-15", "completed": False},
        ]
        window = SimpleNamespace(store=Mock())
        window.store.setting.side_effect = lambda key, default: (
            False if key == "show-week-month-groups" else default)

        with patch("cue.window.date", FixedDate):
            groups = Window.task_sections(window, tasks, group_overdue=True,
                                          group_due_today=True, group_future=True)

        self.assertEqual([(heading, [task["title"] for task in section])
                          for heading, section in groups if section], [
            ("Due Today", ["Today"]),
            ("Later", ["Unscheduled", "Week", "Month", "Later"]),
        ])

    def test_sync_logs_are_private_and_can_move_to_a_new_directory(self):
        first = Path(self.tmp.name) / "first"
        second = Path(self.tmp.name) / "second"
        first.mkdir()
        second.mkdir()
        old_log = first / "sync.log"
        old_log.write_text("existing\n", encoding="utf-8")
        old_log.chmod(0o666)

        try:
            self.assertEqual(configure_sync_log(False, directory=first), old_log)
            self.assertEqual(stat.S_IMODE(old_log.stat().st_mode), 0o600)
            old_handler = next(handler for handler in LOG.handlers if isinstance(handler, PrivateLogHandler))

            new_log = configure_sync_log(True, directory=second)
            new_handler = next(handler for handler in LOG.handlers if isinstance(handler, PrivateLogHandler))
            self.assertEqual(new_log, second / "sync.log")
            self.assertIsNot(old_handler, new_handler)
            self.assertIsNone(old_handler.stream)
            self.assertEqual(stat.S_IMODE(new_log.stat().st_mode), 0o600)
        finally:
            for handler in tuple(LOG.handlers):
                if isinstance(handler, PrivateLogHandler):
                    LOG.removeHandler(handler)
                    handler.close()

    def test_deleting_a_list_removes_its_tasks_and_does_not_restore_the_inbox(self):
        parent = self.store.add_task("inbox", "Inbox parent")
        self.store.add_subtask(parent, "Inbox child")
        self.store.edit_task(parent, {"completed": 1})
        other = self.store.add_list("Other list")
        survivor = self.store.add_task(other, "Keep me")

        self.store.delete_list("inbox")

        reopened = Store(self.store.path)
        self.assertIsNone(reopened.list("inbox"))
        self.assertEqual([task["id"] for task in reopened.tasks()], [survivor])
        self.assertEqual(reopened.query("SELECT id FROM tasks WHERE list_id='inbox'"), [])

    def test_moving_a_local_task_moves_its_subtasks_and_queues_a_cloud_create(self):
        local = self.store.add_list("Local")
        parent = self.store.add_task(local, "Plan trip")
        child = self.store.add_subtask(parent, "Book train")
        self.store.add_account("cloud", "caldav", "Cloud", "https://example.test/", "test")
        remote = self.store.upsert_remote_list("cloud", "tasks", "Tasks")

        self.assertTrue(self.store.move_task(parent, remote))

        moved = {task["id"]: task for task in self.store.pending(remote)}
        self.assertEqual(set(moved), {parent, child})
        self.assertEqual(moved[parent]["list_id"], remote)
        self.assertEqual(moved[child]["parent_id"], parent)

    def test_moving_a_synced_task_local_keeps_a_source_deletion_tombstone(self):
        self.store.add_account("cloud", "caldav", "Cloud", "https://example.test/", "test")
        remote = self.store.upsert_remote_list("cloud", "tasks", "Tasks")
        self.store.reconcile(remote, [task()])
        original = self.store.tasks()[0]

        self.assertTrue(self.store.move_task(original["id"], "inbox"))

        moved = self.store.task(original["id"])
        self.assertEqual(moved["list_id"], "inbox")
        self.assertIsNone(moved["remote_id"])
        deletion, = self.store.pending(remote)
        self.assertTrue(deletion["deleted"])
        self.assertEqual(deletion["remote_id"], original["remote_id"])

    def test_moving_directly_between_cloud_accounts_is_deferred_to_migration(self):
        self.store.add_account("first", "caldav", "First", "https://one.example/", "test")
        self.store.add_account("second", "caldav", "Second", "https://two.example/", "test")
        source = self.store.upsert_remote_list("first", "tasks", "Tasks")
        target = self.store.upsert_remote_list("second", "tasks", "Tasks")
        task_id = self.store.add_task(source, "Keep account boundary")

        with self.assertRaisesRegex(ValueError, "between cloud accounts"):
            self.store.move_task(task_id, target)

        self.assertEqual(self.store.task(task_id)["list_id"], source)

    def test_reminder_debounce_and_completion(self):
        key = self.store.add_task("inbox", "Take a walk")
        self.store.edit_task(key, {"reminder": "2020-01-01T10:00:00+00:00"})
        first = self.store.due_reminders()
        self.assertEqual([row["id"] for row in first], [key])
        self.store.record_notification(first[0])
        self.assertEqual(self.store.due_reminders(), [])
        self.store.snooze(key, "2099-01-01T10:00:00+00:00")
        self.assertEqual(self.store.active_reminders(), [])
        self.store.edit_task(key, {"completed": 1})
        self.assertTrue(self.store.task(key)["completed_at"])
        self.assertEqual(self.store.due_reminders(), [])

    @local_timezone("Europe/Berlin")
    def test_due_date_notifications_use_local_time_and_skip_explicit_reminders(self):
        due = "2026-07-07"
        dated = self.store.add_task("inbox", "Due today", due)
        explicit = self.store.add_task("inbox", "Has an explicit reminder", due)
        self.store.edit_task(explicit, {"reminder": f"{due}T15:00:00+00:00"})
        self.store.add_task("inbox", "Overdue", "2026-07-06")
        self.store.add_task("inbox", "Future", "2026-07-08")
        self.store.add_task("inbox", "Unscheduled")
        completed = self.store.add_task("inbox", "Completed", due)
        self.store.edit_task(completed, {"completed": 1})
        before = datetime.fromisoformat(f"{due}T07:29:59+00:00")
        at = datetime.fromisoformat(f"{due}T07:30:00+00:00")

        self.assertEqual(self.store.due_reminders(now=at), [])
        self.store.set_setting("notify-on-due-date", True)
        self.store.set_setting("due-date-notification-time", "09:30")
        self.assertEqual(self.store.active_reminders(now=before), [])
        notice, = self.store.due_reminders(now=at)
        self.assertEqual(notice["id"], dated)
        self.assertEqual(notice["notification_at"], at.isoformat())
        self.assertEqual(self.store.active_reminders(now=at)[0]["id"], dated)
        self.store.record_notification(notice)

        self.store.set_setting("due-date-notification-time", "08:00")
        self.assertEqual(self.store.due_reminders(now=at), [])
        after = datetime.fromisoformat(f"{due}T15:00:00+00:00")
        self.assertEqual([task["id"] for task in self.store.due_reminders(now=after)], [explicit])

    @local_timezone("UTC")
    def test_due_date_notification_can_be_snoozed_across_midnight_and_rescheduled(self):
        self.store.set_setting("notify-on-due-date", True)
        item = self.store.add_task("inbox", "Due today", "2026-12-07")
        evening = datetime.fromisoformat("2026-12-07T23:55:00+00:00")
        self.store.record_notification(self.store.due_reminders(now=evening)[0])
        snoozed_until = datetime.fromisoformat("2026-12-08T00:05:00+00:00")
        self.store.snooze(item, snoozed_until.isoformat())
        self.assertEqual(self.store.active_reminders(now=evening), [])
        notice, = self.store.due_reminders(now=snoozed_until)
        self.assertEqual(notice["notification_at"], snoozed_until.isoformat())
        self.store.record_notification(notice)
        self.assertEqual(self.store.due_reminders(now=snoozed_until), [])

        self.store.edit_task(item, {"due": "2026-12-08"})
        self.assertEqual(self.store.active_reminders(now=snoozed_until), [])
        next_due = datetime.fromisoformat("2026-12-08T09:00:00+00:00")
        self.assertEqual(self.store.due_reminders(now=next_due)[0]["id"], item)

    def test_completing_a_local_repeat_rolls_its_date_and_reminder_forward(self):
        today = date.today()
        reminder = datetime.combine(today, wall_time(9)).astimezone(timezone.utc).isoformat()
        item = self.store.add_task("inbox", "Check the mail")
        self.store.edit_task(item, {"recurrence": "FREQ=DAILY", "reminder": reminder})
        self.assertEqual(self.store.task(item)["due"], today.isoformat())
        self.store.edit_task(item, {"completed": 1})
        result = self.store.task(item)
        tomorrow = today + timedelta(days=1)
        self.assertEqual(result["due"], tomorrow.isoformat())
        self.assertEqual(datetime.fromisoformat(result["reminder"]).astimezone().time(), wall_time(9))
        self.assertEqual(result["recurrence"], "FREQ=DAILY")
        self.assertFalse(result["completed"])
        self.assertEqual(len(self.store.tasks()), 1)

    def test_tasksorg_repeat_advances_the_same_vtodo_and_preserves_a_relative_alarm(self):
        self.store.add_account("dav", "tasksorg", "Tasks.org", "https://example.test/dav/", "test")
        list_id = self.store.upsert_remote_list("dav", "https://example.test/tasks/", "Tasks")
        today = date.today()
        raw = ICS.replace("DUE;VALUE=DATE:20261208", f"DTSTART;VALUE=DATE:{today - timedelta(days=1):%Y%m%d}\n"
                          f"DUE;VALUE=DATE:{today:%Y%m%d}\nRRULE:FREQ=WEEKLY")
        raw = raw.replace("TRIGGER;VALUE=DATE-TIME:20261208T090000Z", "TRIGGER;RELATED=END:-PT1H")
        self.store.reconcile(list_id, [task(raw)])
        item = self.store.tasks()[0]["id"]
        self.store.edit_task(item, {"completed": 1})
        advanced = self.store.pending(list_id)[0]
        payload = render_ical(advanced)
        self.assertIn(f"DUE;VALUE=DATE:{today + timedelta(days=7):%Y%m%d}", payload)
        self.assertIn(f"DTSTART;VALUE=DATE:{today + timedelta(days=6):%Y%m%d}", payload)
        self.assertIn("RRULE:FREQ=WEEKLY", payload)
        self.assertIn("TRIGGER;RELATED=END:-PT1H", payload)
        self.assertIn("UID:server-task", payload)
        self.assertFalse(task(payload)["completed"])

    @local_timezone("UTC")
    def test_microsoft_completes_the_task_on_the_server_and_saves_the_next_occurrence(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "goa:fixture", "")
        list_id = self.store.upsert_remote_list("ms", "work", "Work")
        repeat = graph_repeat(WEEKDAYS, "2026-12-04")
        due = lambda value: {"dateTime": value + "T00:00:00", "timeZone": "UTC"}
        original = {"id": "walk", "title": "Take a walk", "status": "notStarted", "lastModifiedDateTime": "v1",
                    "dueDateTime": due("2026-12-04"), "recurrence": repeat}
        self.store.reconcile(list_id, [graph_task(original)])
        item = self.store.tasks()[0]["id"]
        self.store.edit_task(item, {"completed": 1})
        self.assertEqual(self.store.task(item)["due"], "2026-12-04")
        remote_next = dict(original, lastModifiedDateTime="v2", dueDateTime=due("2026-12-07"))
        provider = Microsoft(None, None, None, access_token="fixture")
        with patch.object(provider, "api", side_effect=[{"value": [dict(original, checklistItems=[])]}, remote_next]) as api:
            self.assertFalse(sync_list(self.store, list_id, "work", provider))
        api.assert_called_with("PATCH", "me/todo/lists/work/tasks/walk", {"status": "completed"})
        self.assertEqual(self.store.task(item)["due"], "2026-12-07")
        self.assertEqual(self.store.task(item)["recurrence"], WEEKDAYS)
        self.assertFalse(self.store.task(item)["completed"])
        self.assertEqual(len(self.store.tasks()), 1)

    def test_dirty_local_edit_is_not_overwritten(self):
        self.store.add_account("dav", "caldav", "Test", "https://example.test/dav/", "test")
        list_id = self.store.upsert_remote_list("dav", "https://example.test/tasks/", "Tasks")
        self.store.reconcile(list_id, [task()])
        saved = self.store.tasks()[0]
        self.store.edit_task(saved["id"], {"title": "Local edit"})
        self.store.reconcile(list_id, [dict(task(), title="Server edit", remote_version='"2"')])
        self.assertEqual(self.store.task(saved["id"])["title"], "Local edit")
        self.assertEqual(self.store.pending(list_id)[0]["remote_version"], '"1"')

    def test_microsoft_medium_priority_survives_normal_importance_round_trip(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "test", "")
        list_id = self.store.upsert_remote_list("ms", "work", "Work")
        original = {"id": "remote", "title": "Task", "lastModifiedDateTime": "v1",
                    "importance": "high", "checklistItems": []}
        self.store.reconcile(list_id, [graph_task(original)])
        task_id = self.store.tasks()[0]["id"]
        self.store.edit_task(task_id, {"priority": 5})
        normal = dict(original, importance="normal", lastModifiedDateTime="v2")
        provider = Microsoft(None, None, None, access_token="fixture")
        with patch.object(provider, "api", side_effect=[{"value": [original]}, normal]) as api:
            self.assertEqual(sync_list(self.store, list_id, "work", provider), [])
            api.assert_called_with("PATCH", "me/todo/lists/work/tasks/remote", {"importance": "normal"})

        reopened = Store(self.store.path)
        refreshed = dict(normal, title="New title from Microsoft", lastModifiedDateTime="v3")
        reopened.reconcile(list_id, [graph_task(refreshed)])
        item = reopened.task(task_id)
        self.assertEqual(item["title"], refreshed["title"])
        self.assertEqual(item["priority"], 5)
        self.assertFalse(item["dirty"])
        self.assertEqual(graph_fields(item), {})

        reopened.edit_task(task_id, {"priority": 0})
        with patch.object(provider, "api", return_value={"value": [refreshed]}) as api:
            self.assertEqual(sync_list(reopened, list_id, "work", provider), [])
            api.assert_called_once()
        self.assertEqual(reopened.task(task_id)["priority"], 0)
        reopened.edit_task(task_id, {"priority": 5})
        with patch.object(provider, "api", return_value={"value": [refreshed]}) as api:
            self.assertEqual(sync_list(reopened, list_id, "work", provider), [])
            api.assert_called_once()
        self.assertEqual(reopened.task(task_id)["priority"], 5)
        reopened.reconcile(list_id, [graph_task(dict(refreshed, importance="low", lastModifiedDateTime="v4"))])
        self.assertEqual(reopened.task(task_id)["priority"], 9)

    def test_microsoft_delete_conflict_requires_review_and_rechecks_version(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "test", "")
        list_id = self.store.upsert_remote_list("ms", "work", "Work")
        original = {"id": "remote", "title": "Original", "lastModifiedDateTime": "v1", "checklistItems": []}
        self.store.reconcile(list_id, [graph_task(original)])
        task_id = self.store.tasks()[0]["id"]
        self.store.delete_task(task_id)
        provider = Microsoft(None, None, None, access_token="fixture")

        updated = dict(original, title="Updated in Microsoft", lastModifiedDateTime="v2")
        with patch.object(provider, "api", return_value={"value": [updated]}) as api:
            self.assertTrue(sync_list(self.store, list_id, "work", provider))
            api.assert_called_once()
        conflict, = self.store.delete_conflicts()
        self.assertTrue(self.store.resolve_delete_conflict(conflict, delete=True))

        newer = dict(updated, lastModifiedDateTime="v3")
        with patch.object(provider, "api", return_value={"value": [newer]}) as api:
            self.assertTrue(sync_list(self.store, list_id, "work", provider))
            api.assert_called_once()
        self.assertFalse(self.store.resolve_delete_conflict(conflict, delete=True))
        latest, = self.store.delete_conflicts()
        self.assertTrue(self.store.resolve_delete_conflict(latest, delete=True))

        with patch.object(provider, "api", side_effect=[{"value": [newer]}, None]) as api:
            self.assertEqual(sync_list(self.store, list_id, "work", provider), [])
            api.assert_called_with("DELETE", "me/todo/lists/work/tasks/remote")
        self.assertFalse(self.store.delete_conflicts())
        self.assertFalse(self.store.pending(list_id))

    def test_microsoft_delete_conflict_can_keep_the_server_copy(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "test", "")
        list_id = self.store.upsert_remote_list("ms", "work", "Work")
        original = {"id": "remote", "title": "Original", "lastModifiedDateTime": "v1", "checklistItems": []}
        self.store.reconcile(list_id, [graph_task(original)])
        task_id = self.store.tasks()[0]["id"]
        self.store.delete_task(task_id)
        provider = Microsoft(None, None, None, access_token="fixture")
        updated = dict(original, title="Updated in Microsoft", lastModifiedDateTime="v2")
        with patch.object(provider, "api", return_value={"value": [updated]}) as api:
            self.assertTrue(sync_list(self.store, list_id, "work", provider))
            conflict, = self.store.delete_conflicts()
            self.assertTrue(self.store.resolve_delete_conflict(conflict, delete=False))
            self.assertEqual(sync_list(self.store, list_id, "work", provider), [])
        self.assertEqual([call.args[0] for call in api.call_args_list], ["GET", "GET"])
        self.assertEqual(self.store.task(task_id)["title"], updated["title"])
        self.assertFalse(self.store.delete_conflicts())

    def test_disconnect_can_keep_lists_and_unsynced_changes(self):
        self.store.add_account("dav", "caldav", "Test", "https://example.test/dav/", "test")
        list_id = self.store.upsert_remote_list("dav", "https://example.test/tasks/", "Trips")
        self.store.reconcile(list_id, [task()])
        parent = self.store.tasks()[0]["id"]
        self.store.edit_task(parent, {"title": "Local edit"})
        child = self.store.add_subtask(parent, "Pack a bag")
        deleted = self.store.add_subtask(parent, "Discarded")
        self.store.delete_task(deleted)
        self.assertIn(deleted, {item["id"] for item in self.store.pending(list_id) if item["deleted"]})
        self.store.set_list_color(list_id, 6)
        self.assertEqual(self.store.upsert_remote_list("dav", "https://example.test/tasks/", "Rail Trips"), list_id)
        self.assertEqual(self.store.lists("dav")[0]["color"], 6)

        self.store.remove_account("dav", keep_local=True)

        self.assertEqual(self.store.accounts(), [])
        local = next(item for item in self.store.lists() if item["id"] == list_id)
        self.assertIsNone(local["account_id"])
        self.assertEqual(local["color"], 6)
        self.assertEqual(self.store.task(parent)["title"], "Local edit")
        self.assertIsNone(self.store.task(parent)["remote_id"])
        self.assertEqual(self.store.task(child)["parent_id"], parent)
        self.assertFalse(self.store.query("SELECT id FROM tasks WHERE id=?", (deleted,)))
        self.assertFalse(self.store.pending(list_id))

    def test_disconnect_discards_only_the_selected_accounts_cache(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "goa:old", "")
        self.store.add_account("other", "microsoft", "Microsoft To Do", "goa:active", "")
        old = self.store.upsert_remote_list("ms", "work", "Work")
        active = self.store.upsert_remote_list("other", "work", "Work")
        self.store.add_subtask(self.store.add_task(old, "Parent"), "Child")
        surviving = self.store.add_task(active, "Other account task")
        inbox = self.store.add_task("inbox", "Inbox task")

        self.store.remove_account("ms", keep_local=False)

        self.assertEqual([item["id"] for item in self.store.accounts()], ["other"])
        self.assertEqual({item["id"] for item in self.store.lists()}, {"inbox", active})
        self.assertEqual({item["id"] for item in self.store.tasks()}, {inbox, surviving})

    def test_subtask_schema_upgrade_preserves_tasks(self):
        separate = Path(self.tmp.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(separate)) as db, db:
            db.executescript("""CREATE TABLE tasks (
                id TEXT PRIMARY KEY, list_id TEXT, title TEXT, due TEXT
            );
            INSERT INTO tasks VALUES ('original', 'inbox', 'An existing task', NULL);""")
        for _startup in range(2):
            Store(separate)
        with closing(sqlite3.connect(separate)) as db, db:
            self.assertEqual(db.execute("SELECT title,parent_id FROM tasks").fetchall(),
                             [("An existing task", None)])

    def test_list_preferences_survive_upgrade_and_sync(self):
        legacy = Path(self.tmp.name) / "legacy-lists.sqlite3"
        with closing(sqlite3.connect(legacy)) as db, db:
            db.executescript("""CREATE TABLE lists (id TEXT PRIMARY KEY, name TEXT NOT NULL, account_id TEXT,
                color INTEGER NOT NULL DEFAULT 0, remote_id TEXT, migration_key TEXT UNIQUE,
                UNIQUE(account_id, remote_id));
                INSERT INTO lists (id, name, color) VALUES ('old-list', 'Saved', 3);""")
        upgraded = Store(legacy)
        saved = next(item for item in upgraded.lists() if item["id"] == "old-list")
        self.assertEqual((saved["name"], saved["color"], saved["hidden"], saved["favorite"]), ("Saved", 3, 0, 0))
        upgraded.add_account("ms", "microsoft", "Microsoft To Do", "goa:fixture", "")
        linked = upgraded.upsert_remote_list("ms", "work", "Work")
        upgraded.set_list_hidden(linked, True)
        upgraded.set_list_favorite(linked, True)
        reopened = Store(legacy)
        self.assertEqual(reopened.upsert_remote_list("ms", "work", "Renamed"), linked)
        self.assertEqual(reopened.lists("ms")[0]["hidden"], 1)
        self.assertEqual(reopened.lists("ms")[0]["favorite"], 1)

    def test_unscheduled_view_inherits_the_previous_section_setting(self):
        self.store.set_setting("unscheduled-section", True)
        upgraded = Store(self.store.path)
        self.assertTrue(upgraded.setting("show-unscheduled-view"))
        upgraded.set_setting("show-unscheduled-view", False)
        self.assertFalse(Store(self.store.path).setting("show-unscheduled-view"))

    def test_existing_cached_repeats_are_restored_on_upgrade(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "goa:fixture", "")
        self.store.add_account("dav", "tasksorg", "Tasks.org", "https://example.test/dav/", "test")
        ms = self.store.upsert_remote_list("ms", "work", "Work")
        dav = self.store.upsert_remote_list("dav", "https://example.test/tasks/", "Trips")
        self.store.reconcile(ms, [graph_task({"id": "walk", "title": "Take a walk",
                                             "dueDateTime": {"dateTime": "2026-12-07T00:00:00"},
                                             "recurrence": graph_repeat(WEEKDAYS, "2026-12-07")})])
        self.store.reconcile(dav, [task(ICS.replace("PRIORITY:1", "PRIORITY:1\nRRULE:FREQ=MONTHLY"))])
        with self.store.db() as db:
            db.execute("ALTER TABLE tasks DROP COLUMN recurrence")
        upgraded = Store(self.store.path)
        self.assertEqual({row["title"]: row["recurrence"] for row in upgraded.tasks()},
                         {"Take a walk": WEEKDAYS, "Train tickets": "FREQ=MONTHLY"})

    def test_existing_microsoft_custom_repeat_becomes_editable_offline(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "goa:fixture", "")
        list_id = self.store.upsert_remote_list("ms", "work", "Work")
        due = "2026-12-07"
        rule = "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE"
        self.store.reconcile(list_id, [graph_task({"id": "walk", "title": "Take a walk",
                                                  "dueDateTime": {"dateTime": due + "T00:00:00"},
                                                  "recurrence": graph_repeat(rule, due)})])
        with self.store.db() as db:
            db.execute("UPDATE tasks SET recurrence=? WHERE list_id=?", (GRAPH_CUSTOM, list_id))
        reopened = Store(self.store.path)
        self.assertEqual(reopened.tasks()[0]["recurrence"], rule)

    @local_timezone("Europe/Berlin")
    def test_existing_microsoft_cache_repairs_shifted_dates_and_preserves_pending_edits(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "goa:fixture", "")
        list_id = self.store.upsert_remote_list("ms", "work", "Work")
        native = {"dueDateTime": {"dateTime": "2026-12-08T23:00:00.0000000", "timeZone": "UTC"}}
        recurring = dict(native, recurrence=graph_repeat("FREQ=WEEKLY", "2026-12-09"))
        self.store.reconcile(list_id, [graph_task(dict(recurring, id="weekly", title="Weekly")),
                                       *(graph_task(dict(native, id=name, title=name))
                                         for name in ("edited title", "edited date", "cleared date"))])
        items = {item["title"]: item["id"] for item in self.store.tasks()}
        with self.store.db() as db:
            db.execute("DELETE FROM settings WHERE key='microsoft-mixed-due-dates-v3'")
            db.execute("INSERT OR REPLACE INTO settings VALUES ('microsoft-date-only-due-dates-v2', 'true')")
            db.execute("UPDATE tasks SET due='2026-12-08' WHERE list_id=?", (list_id,))
            db.execute("UPDATE tasks SET recurrence='FREQ=WEEKLY;BYDAY=WE' WHERE id=?", (items["Weekly"],))
        self.store.edit_task(items["edited title"], {"title": "Local title"})
        self.store.edit_task(items["edited date"], {"due": "2026-12-10"})
        self.store.edit_task(items["cleared date"], {"due": None})

        upgraded = Store(self.store.path)
        cached = upgraded.task(items["Weekly"])
        self.assertEqual(cached["due"], "2026-12-09")
        self.assertEqual(cached["recurrence"], "FREQ=WEEKLY")
        self.assertFalse(cached["dirty"])
        pending = upgraded.task(items["edited title"])
        self.assertEqual(pending["due"], "2026-12-09")
        self.assertEqual(graph_fields(pending), {"title": "Local title"})
        self.assertEqual(upgraded.task(items["edited date"])["due"], "2026-12-10")
        self.assertIsNone(upgraded.task(items["cleared date"])["due"])
        upgraded.edit_task(items["Weekly"], {"due": "2026-12-08"})
        self.assertEqual(Store(self.store.path).task(items["Weekly"])["due"], "2026-12-08")

    def test_local_subtasks_persist_and_delete_as_a_branch(self):
        parent = self.store.add_task("inbox", "Parent")
        child = self.store.add_subtask(parent, "Child")
        step = self.store.add_subtask(child, "Nested step")
        reopened = Store(self.store.path)
        reopened.edit_task(child, {"completed": 1})
        self.assertEqual(reopened.task(child)["parent_id"], parent)
        self.assertEqual(reopened.task(child)["completed"], 1)
        self.assertEqual(reopened.task(step)["parent_id"], child)
        self.assertEqual(reopened.descendant_count(parent), 2)
        reopened.delete_task(parent)
        self.assertFalse(reopened.tasks())

    def test_subtasks_can_be_reordered_and_keep_their_order(self):
        parent = self.store.add_task("inbox", "Parent")
        first = self.store.add_subtask(parent, "First")
        second = self.store.add_subtask(parent, "Second")
        third = self.store.add_subtask(parent, "Third")

        self.assertTrue(self.store.move_subtask(third, first))
        reopened = Store(self.store.path)
        children = reopened.query("""SELECT id FROM tasks WHERE parent_id=? AND deleted=0
            ORDER BY sort_order,rowid""", (parent,))
        self.assertEqual([item["id"] for item in children], [third, first, second])
        self.assertTrue(reopened.move_subtask(third, second, after=True))
        children = reopened.query("""SELECT id FROM tasks WHERE parent_id=? AND deleted=0
            ORDER BY sort_order,rowid""", (parent,))
        self.assertEqual([item["id"] for item in children], [first, second, third])
        self.assertFalse(reopened.move_subtask(parent, first))

    def test_remote_subtasks_link_when_parent_arrives_and_cycles_stay_visible(self):
        self.store.add_account("dav", "caldav", "Test", "https://example.test/dav/", "test")
        list_id = self.store.upsert_remote_list("dav", "https://example.test/tasks/", "Tasks")
        parent = dict(task(), title="Parent")
        child = dict(task(), remote_id="child.ics", title="Child", relation_uid="child",
                     parent_uid=parent["relation_uid"])
        self.store.reconcile(list_id, [child, parent])
        rows = {item["title"]: item for item in self.store.tasks()}
        self.assertEqual(rows["Child"]["parent_id"], rows["Parent"]["id"])
        self.store.reconcile(list_id, [child, dict(parent, parent_uid="child")])
        self.assertTrue(all(item["parent_id"] is None for item in self.store.tasks()))

    def test_microsoft_subtasks_sync_after_new_parent(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "test", "")
        list_id = self.store.upsert_remote_list("ms", "my-list", "Source")
        parent = self.store.add_task(list_id, "Plan visit")
        child = self.store.add_subtask(parent, "Book train")
        self.assertIsNone(self.store.add_subtask(child, "Cannot nest a Microsoft checklist"))
        with patch("cue.providers.token_request", return_value={"access_token": "fixture"}):
            provider = Microsoft("app", "fixture", lambda *_: None)
        with patch.object(provider, "api", side_effect=[
            {"value": []},
            {"id": "parent", "title": "Plan visit", "lastModifiedDateTime": "version"},
            {"id": "child", "displayName": "Book train", "isChecked": False},
        ]) as api:
            self.assertEqual(sync_list(self.store, list_id, "my-list", provider), [])
        self.assertEqual(api.call_args_list[2].args[:2],
                         ("POST", "me/todo/lists/my-list/tasks/parent/checklistItems"))
        self.assertEqual(self.store.task(child)["parent_id"], parent)
        self.assertFalse(self.store.pending(list_id))

    def test_account_sync_publishes_all_lists_before_fetching_any_tasks(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "test", "")
        account = self.store.accounts()[0]
        with patch("cue.providers.token_request", return_value={"access_token": "fixture"}):
            provider = Microsoft("app", "fixture", lambda *_: None)
        progress_reports = []

        def progress(update):
            self.assertEqual(update.account_id, "ms")
            if update.refresh:
                self.assertCountEqual([item["name"] for item in self.store.lists("ms")], ["Tasks", "Personal", "Work"])
            progress_reports.append((update.message, [item["title"] for item in self.store.tasks()]))

        def tasks(remote_id, **_options):
            self.assertCountEqual([item["name"] for item in self.store.lists("ms")], ["Tasks", "Personal", "Work"])
            if remote_id == "tasks":
                raise SyncError("Try syncing Tasks again later.")
            if remote_id == "personal":
                return [graph_task({"id": "coffee", "title": "Buy coffee", "categories": ["Errands"]})]
            return []

        with patch.object(provider, "lists", return_value=[("tasks", "Tasks"), ("personal", "Personal"), ("work", "Work")]):
            with patch.object(provider, "tasks", side_effect=tasks):
                lists, message = sync_account(self.store, account, provider=provider, progress=progress)
        self.assertEqual(len(lists), 3)
        self.assertEqual(message, "Try syncing Tasks again later.")
        self.assertEqual(self.store.tasks()[0]["title"], "Buy coffee")
        self.assertEqual(progress_reports[0], ("Finding task lists…", []))
        self.assertEqual(progress_reports[-2], ("Syncing 3 of 3 · Work", ["Buy coffee"]))
        self.assertEqual(progress_reports[-1], (None, ["Buy coffee"]))

    def test_microsoft_sync_keeps_tasks_and_resumes_checklists_after_throttling(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "goa:fixture", "test@example.test")
        account = self.store.accounts()[0]
        list_id = self.store.upsert_remote_list("ms", "work", "Work")
        root = "me/todo/lists/work/tasks"
        graph_rows = [{"id": identifier, "title": name, "lastModifiedDateTime": "version"}
                      for identifier, name in [("a", "First task"), ("b", "Second task")]]
        step = graph_checklist("b", {"id": "cached", "displayName": "Previously downloaded"})
        self.store.reconcile(list_id, [graph_task(graph_rows[1]), step])
        provider = Microsoft(None, None, None, access_token="fixture")
        now = time()

        def primed_api(method, path):
            self.assertEqual(method, "GET")
            if path == root + "?$expand=checklistItems":
                return {"value": graph_rows}
            self.assertEqual({row["title"] for row in self.store.tasks()},
                             {"First task", "Second task", "Previously downloaded"})
            if path == root + "/a/checklistItems":
                return {"value": [{"id": "first", "displayName": "Keep this step"}]}
            self.assertEqual(path, root + "/b/checklistItems")
            raise ResponseError(429, {"Retry-After": "3600"})

        with patch("cue.sync.time", return_value=now), patch.object(provider, "api", side_effect=primed_api):
            _, status = sync_account(self.store, account, provider=provider, remote_lists=[("work", "Work")])
        self.assertIn("Cue will retry sync", status)
        self.assertEqual(sync_retry_at(self.store, account), now + 3600)
        self.assertCountEqual([row["title"] for row in self.store.tasks()],
                              ["First task", "Second task", "Keep this step", "Previously downloaded"])

        reopened = Store(self.store.path)
        with patch("cue.sync.time", return_value=now + 3599), patch("cue.sync.make_provider") as create:
            _, status = sync_account(reopened, account)
            self.assertIn("Cue will retry sync", status)
            create.assert_not_called()

        def resumed_api(method, path):
            self.assertEqual(method, "GET")
            if path == root + "?$expand=checklistItems":
                return {"value": graph_rows}
            self.assertEqual(path, root + "/b/checklistItems")
            return {"value": [{"id": "latest", "displayName": "New second step"}]}

        with patch("cue.sync.time", return_value=now + 3600), patch.object(provider, "api", side_effect=resumed_api) as api:
            _, status = sync_account(reopened, account, provider=provider, remote_lists=[("work", "Work")])
        self.assertEqual(status, "Up to date")
        self.assertEqual(api.call_count, 2)
        self.assertEqual(sync_retry_at(reopened, account), 0)
        self.assertCountEqual([row["title"] for row in reopened.tasks()],
                              ["First task", "Second task", "Keep this step", "New second step"])

    def test_microsoft_connection_keeps_rate_limit_when_readded(self):
        self.store.add_account("old", "microsoft", "Microsoft To Do", "goa:old", "test@example.test")
        original = self.store.accounts()[0]
        provider = Mock(lists=Mock(side_effect=ResponseError(429, {"retry-after": "240"})))
        now = time()
        with patch("cue.sync.time", return_value=now):
            self.assertIsNone(check_microsoft_access(self.store, original, provider))
            self.store.remove_account("old", keep_local=False)
            self.store.add_account("new", "microsoft", "Microsoft To Do", "goa:new", "Test@example.test")
            reconnected = self.store.accounts()[0]
            self.assertIsNone(check_microsoft_access(self.store, reconnected, provider))
        self.assertEqual(sync_retry_at(self.store, reconnected), now + 240)
        provider.lists.assert_called_once()

    def test_microsoft_preview_keeps_completed_task_pages_after_throttling(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "goa:fixture", "")
        account = self.store.accounts()[0]
        provider = Microsoft(None, None, None, access_token="fixture")
        with patch.object(provider, "api", side_effect=[
            {"value": [{"id": "first", "title": "First page task"}], "@odata.nextLink": "page-two"},
            ResponseError(429, {"Retry-After": "60"}),
        ]):
            _, status = sync_account(self.store, account, provider=provider, remote_lists=[("work", "Work")])
        self.assertIn("Cue will retry sync", status)
        self.assertEqual([row["title"] for row in self.store.tasks()], ["First page task"])

    def test_stop_does_not_fetch_more_pages_and_saves_downloaded_tasks(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "goa:fixture", "")
        account = self.store.accounts()[0]
        provider = Microsoft(None, None, None, access_token="fixture")
        cancel = Event()

        def first_page(*_args):
            cancel.set()
            return {"value": [{"id": "first", "title": "First page task"}], "@odata.nextLink": "page-two"}

        with patch.object(provider, "api", side_effect=first_page) as api, self.assertRaises(SyncStopped):
            sync_account(self.store, account, provider=provider, remote_lists=[("work", "Work")], cancelled=cancel)
        api.assert_called_once()
        self.assertEqual(self.store.accounts()[0]["message"], "Sync stopped")
        self.assertEqual([row["title"] for row in self.store.tasks()], ["First page task"])

    def test_stop_finishes_recording_an_accepted_caldav_write(self):
        self.store.add_account("dav", "caldav", "Test", "https://example.test/dav/", "test")
        account = self.store.accounts()[0]
        href = "https://example.test/tasks/"
        list_id = self.store.upsert_remote_list("dav", href, "Tasks")
        first = self.store.add_task(list_id, "First queued task")
        second = self.store.add_task(list_id, "Second queued task")
        provider = CalDAV(account["endpoint"], account["username"], "fixture")
        cancel = Event()
        writes = {}

        def request(method, url, _headers, body):
            if method == "REPORT":
                return b'<d:multistatus xmlns:d="DAV:"/>', {}
            if method == "PUT":
                writes[url] = body
                cancel.set()
                return b"", {}
            self.assertEqual(method, "GET")
            return writes[url], {"ETag": '"uploaded"'}

        with patch("cue.providers.request", side_effect=request) as api, self.assertRaises(SyncStopped):
            sync_account(self.store, account, provider=provider, remote_lists=[(href, "Tasks")], cancelled=cancel)
        self.assertEqual([call.args[0] for call in api.call_args_list], ["REPORT", "PUT", "GET"])
        self.assertFalse(self.store.task(first)["dirty"])
        self.assertTrue(self.store.task(second)["dirty"])

    def test_microsoft_rate_limit_stops_writes_and_backs_off(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "goa:fixture", "")
        account = self.store.accounts()[0]
        list_id = self.store.upsert_remote_list("ms", "work", "Work")
        self.store.add_task(list_id, "First queued task")
        self.store.add_task(list_id, "Second queued task")
        provider = Microsoft(None, None, None, access_token="fixture")
        now = time()
        for offset, next_retry in [(0, 60), (60, 180)]:
            with patch("cue.sync.time", return_value=now + offset), patch.object(provider, "api", side_effect=[
                {"value": []}, ResponseError(429, {}),
            ]) as api:
                sync_account(self.store, account, provider=provider, remote_lists=[("work", "Work")])
            self.assertEqual(api.call_count, 2)
            self.assertEqual(sync_retry_at(self.store, account), now + next_retry)
        self.assertEqual(len(self.store.pending(list_id)), 2)
        self.assertTrue(all(not row["sync_error"] for row in self.store.pending(list_id)))

    def test_remote_branch_removes_children_before_parent(self):
        self.store.add_account("dav", "caldav", "Test", "https://example.test/dav/", "test")
        list_id = self.store.upsert_remote_list("dav", "https://example.test/tasks/", "Tasks")
        self.store.reconcile(list_id, [task(), dict(task(), remote_id="child.ics", relation_uid="child",
                                                  parent_uid=task()["relation_uid"])])
        parent = next(item for item in self.store.tasks() if not item["parent_id"])
        self.store.delete_task(parent["id"])
        queue = self.store.pending(list_id)
        self.assertEqual([item["relation_uid"] for item in queue], ["child", parent["relation_uid"]])
        self.assertTrue(self.store.waiting_children(parent["id"]))
        self.store.note_upload(queue[0])
        self.assertFalse(self.store.waiting_children(parent["id"]))

    def test_migration_preserves_source_is_idempotent_and_verifies(self):
        self.store.add_account("ms", "microsoft", "Microsoft To Do", "test", "")
        self.store.add_account("dav", "caldav", "Test", "https://example.test/dav/", "test")
        source = self.store.upsert_remote_list("ms", "list", "Source")
        target_url = "https://example.test/tasks/"
        target = self.store.upsert_remote_list("dav", target_url, "Destination")
        parent = graph_task({"id": "parent", "title": "Train tickets", "lastModifiedDateTime": "version"})
        child = graph_checklist("parent", {"id": "step", "displayName": "Find seats", "isChecked": True})
        self.store.reconcile(source, [child, parent])
        self.assertEqual(self.store.queue_migration("ms", target), 2)
        self.assertEqual(self.store.queue_migration("ms", target), 0)

        class FakeDestination:
            copies = {}

            def tasks(self, _url):
                return list(self.copies.values())

            def write(self, url, pending, _remote):
                href = url + pending["id"] + ".ics"
                raw = render_ical(pending)
                self.copies[href] = parse_ical(raw, href, '"1"')
                return self.copies[href]

        fake = FakeDestination()
        with patch("cue.sync.make_provider", return_value=fake):
            self.assertEqual(verify_migration(self.store, target, "ms"), (2, 2))
            self.assertEqual(verify_migration(self.store, target, "ms"), (2, 2))
        copied = {item["title"]: item for item in fake.copies.values()}
        self.assertEqual(copied["Find seats"]["parent_uid"], copied["Train tickets"]["relation_uid"])
        self.assertEqual(len(self.store.migration_tasks("ms")), 2)


class ProviderTest(unittest.TestCase):
    def test_microsoft_due_dates_read_local_midnight_encoded_in_utc(self):
        cases = (("Europe/Berlin", "2026-12-08T23:00:00.0000000", "2026-12-09"),
                 ("Europe/Berlin", "2026-07-07T22:00:00.0000000", "2026-07-08"),
                 ("America/New_York", "2026-12-09T05:00:00.0000000", "2026-12-09"))
        for zone, stamp, day in cases:
            with self.subTest(zone=zone, stamp=stamp), local_timezone(zone):
                remote = graph_task({"id": "fixture", "title": "Due task",
                                     "dueDateTime": {"dateTime": stamp, "timeZone": "UTC"}})
                self.assertEqual(remote["due"], day)
                self.assertEqual(graph_fields(dict(remote, title="Updated")), {"title": "Updated"})

    def test_microsoft_due_dates_round_trip_as_calendar_dates_in_every_timezone(self):
        for zone in ('Europe/Berlin', 'America/New_York'):
            day = '2026-12-07'
            with self.subTest(zone=zone, day=day), local_timezone(zone):
                due = {"dateTime": day + "T00:00:00", "timeZone": "UTC"}
                remote = graph_task({"id": "fixture", "title": "Due task", "dueDateTime": due})
                self.assertEqual(remote["due"], day)
                self.assertEqual(graph_fields(dict(remote, raw=None))["dueDateTime"], due)
                self.assertEqual(graph_fields(dict(remote, title="Updated")), {"title": "Updated"})

    @local_timezone("Europe/Berlin")
    def test_microsoft_due_date_edit_survives_server_date_normalization(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "microsoft-due.sqlite3")
            store.add_account("ms", "microsoft", "Microsoft To Do", "goa:fixture", "")
            list_id = store.upsert_remote_list("ms", "work", "Work")
            original = {"id": "fixture", "title": "Task", "lastModifiedDateTime": "v1",
                        "dueDateTime": {"dateTime": "2026-12-07T23:00:00.0000000", "timeZone": "UTC"}}
            store.reconcile(list_id, [graph_task(original)])
            item = store.tasks()[0]["id"]
            self.assertEqual(store.task(item)["due"], "2026-12-08")
            store.edit_task(item, {"due": "2026-12-09"})
            provider = Microsoft(None, None, None, access_token="fixture")

            def api(method, _path, values=None):
                if method == "GET":
                    return {"value": [dict(original, checklistItems=[])]}
                due = values["dueDateTime"]
                normalized = {"dateTime": due["dateTime"][:10] + "T00:00:00", "timeZone": due["timeZone"]}
                return dict(original, lastModifiedDateTime="v2", dueDateTime=normalized)

            with patch.object(provider, "api", side_effect=api) as request:
                self.assertEqual(sync_list(store, list_id, "work", provider), [])
            request.assert_called_with("PATCH", "me/todo/lists/work/tasks/fixture",
                                       {"dueDateTime": {"dateTime": "2026-12-09T00:00:00",
                                                        "timeZone": "UTC"}})
            self.assertEqual(store.task(item)["due"], "2026-12-09")
            self.assertFalse(store.pending(list_id))

    @local_timezone("UTC")
    def test_microsoft_rebases_due_edit_across_unrelated_version_change(self):
        original = {"id": "fixture", "title": "Task", "lastModifiedDateTime": "v1"}
        task = dict(graph_task(original), id="local", list_id="list", due="2026-12-07", deleted=0,
                    parent_id=None, parent_uid=None)
        latest = graph_task(dict(original, lastModifiedDateTime="v2", categories=["Work"]))
        updated = dict(original, lastModifiedDateTime="v3",
                       dueDateTime={"dateTime": "2026-12-07T00:00:00", "timeZone": "UTC"})
        provider = Microsoft(None, None, None, access_token="fixture")
        with patch.object(provider, "api", return_value=updated) as api:
            result = provider.write("list", task, latest)
        api.assert_called_once_with("PATCH", "me/todo/lists/list/tasks/fixture",
                                    {"dueDateTime": updated["dueDateTime"]})
        self.assertEqual(result["due"], "2026-12-07")

        changed_due = graph_task(dict(original, lastModifiedDateTime="v2",
                                      dueDateTime={"dateTime": "2026-12-08T00:00:00", "timeZone": "UTC"}))
        with self.assertRaisesRegex(SyncError, "Microsoft copy changed"):
            provider.write("list", task, changed_due)

    def test_weekday_and_finite_repeat_rules_follow_the_calendar(self):
        friday = date(2026, 12, 4)
        self.assertEqual(next_occurrence(WEEKDAYS, friday.isoformat(), today=friday), ("2026-12-07", WEEKDAYS))
        self.assertEqual(next_occurrence("FREQ=DAILY;COUNT=2", friday.isoformat(), today=friday),
                         ("2026-12-05", "FREQ=DAILY;COUNT=1"))
        self.assertEqual(next_occurrence("FREQ=DAILY;COUNT=1", friday.isoformat(), today=friday), (None, None))

    @local_timezone("UTC")
    def test_microsoft_repeat_writes_a_native_pattern_and_preserves_a_custom_rule(self):
        due = "2026-12-07"
        original = {"id": "walk", "title": "Take a walk", "dueDateTime": {"dateTime": due + "T00:00:00"}}
        task = graph_task(original)
        weekly = graph_fields(dict(task, recurrence="FREQ=WEEKLY"))["recurrence"]
        self.assertEqual(weekly["pattern"]["daysOfWeek"], ["monday"])
        self.assertEqual(weekly["range"], {"type": "noEnd", "startDate": due})
        custom = {"pattern": {"type": "relativeMonthly", "interval": 1, "daysOfWeek": ["monday"], "index": "second"},
                  "range": {"type": "noEnd", "startDate": due}}
        task = graph_task(dict(original, recurrence=custom))
        self.assertEqual(task["recurrence"], GRAPH_CUSTOM)
        self.assertEqual(graph_fields(dict(task, title="Walk the dog")), {"title": "Walk the dog"})
        self.assertEqual(graph_fields(dict(task, recurrence=None)), {"recurrence": None})

    def test_custom_weekly_repeat_round_trips_through_microsoft_and_advances_on_selected_days(self):
        due = "2026-12-07"
        custom = "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE"
        native = graph_repeat(custom, due)
        self.assertEqual(native["pattern"], {"type": "weekly", "interval": 2,
                                             "daysOfWeek": ["monday", "wednesday"], "firstDayOfWeek": "monday"})
        downloaded = graph_task({"id": "walk", "title": "Take a walk", "dueDateTime": {"dateTime": due + "T00:00:00"},
                                 "recurrence": native})
        self.assertEqual(downloaded["recurrence"], custom)
        monday = date.fromisoformat(due)
        wednesday = date(2026, 12, 9)
        self.assertEqual(next_occurrence(custom, due, today=monday), ("2026-12-09", custom))
        self.assertEqual(next_occurrence(custom, wednesday.isoformat(), today=wednesday), ("2026-12-21", custom))

    def test_microsoft_online_account_uses_only_the_selected_gnome_token(self):
        def fixture(identifier, provider):
            account = SimpleNamespace(props=SimpleNamespace(
                id=identifier, provider_type=provider, is_temporary=False,
                calendar_disabled=False, attention_needed=False))
            oauth = Mock()
            oauth.call_get_access_token_sync.return_value = ("fixture-token", 60)
            return SimpleNamespace(get_account=lambda: account, get_calendar=lambda: object(),
                                   get_oauth2_based=lambda: oauth)

        selected = fixture("selected", "ms_graph")
        others = [fixture("other", "ms_graph"), fixture("google", "google")]
        client = SimpleNamespace(get_accounts=lambda: [*others, selected])
        library = SimpleNamespace(Client=SimpleNamespace(new_sync=lambda _: client))
        account = {"id": "cue-account", "kind": "microsoft",
                   "endpoint": online_accounts.ACCOUNT_PREFIX + "selected"}
        with patch("cue.online_accounts.goa_library", return_value=library):
            with patch("cue.sync.load_secret") as keyring:
                provider = make_provider(account)
                self.assertEqual(provider.headers["Authorization"], "Bearer fixture-token")
                keyring.assert_not_called()
            selected.get_account().props.calendar_disabled = True
            with self.assertRaisesRegex(SyncError, "Enable Calendars"):
                make_provider(account)
        selected.get_oauth2_based().call_get_access_token_sync.assert_called_once_with(None)
        for obj in others:
            obj.get_oauth2_based().call_get_access_token_sync.assert_not_called()

    def test_caldav_subtask_relation_preserves_other_links(self):
        raw = ICS.replace("SUMMARY:Train tickets", "RELATED-TO:parent\n"
                          "RELATED-TO;RELTYPE=SIBLING:other\nSUMMARY:Train tickets")
        current = task(raw)
        self.assertEqual(current["parent_uid"], "parent")
        updated = render_ical(dict(current, id="task", title="Change seats"))
        self.assertIn("RELATED-TO;RELTYPE=SIBLING:other", updated)
        self.assertEqual(task(updated)["parent_uid"], "parent")
        new = render_ical(dict(current, id="new", raw=None, parent_uid="server-task"))
        self.assertIn("RELATED-TO;RELTYPE=PARENT:server-task", new)
        self.assertEqual(task(new)["parent_uid"], "server-task")

    def test_microsoft_checklist_fallback_and_conditional_update(self):
        with patch("cue.providers.token_request", return_value={"access_token": "fixture"}):
            provider = Microsoft("app", "fixture", lambda *_: None)
        with patch.object(provider, "api", side_effect=[
            ResponseError(400, {}),
            {"value": [{"id": "parent", "title": "Task"}]},
            {"value": [{"id": "step", "displayName": "First step", "isChecked": False}]},
            {"id": "step", "displayName": "First step", "isChecked": True},
        ]) as api:
            parent, child = provider.tasks("list")
            self.assertEqual(child["parent_uid"], parent["relation_uid"])
            changed = provider.write("list", dict(child, completed=1, deleted=0), child)
            self.assertEqual(changed["completed"], 1)
        self.assertEqual(api.call_args.args,
                         ("PATCH", "me/todo/lists/list/tasks/parent/checklistItems/step",
                          {"displayName": "First step", "isChecked": True}))
        with self.assertRaisesRegex(SyncError, "copy of this subtask changed"):
            provider.write("list", dict(child, completed=1, deleted=0), changed)

    def test_microsoft_creates_a_list_in_the_signed_in_account(self):
        provider = Microsoft(None, None, None, access_token="fixture")
        with patch.object(provider, "api", return_value={"id": "new-list", "displayName": "Travel"}) as api:
            self.assertEqual(provider.create_list("Travel"), ("new-list", "Travel"))
        api.assert_called_once_with("POST", "me/todo/lists", {"displayName": "Travel"})

    def test_microsoft_deletes_custom_lists_and_protects_builtin_lists(self):
        provider = Microsoft(None, None, None, access_token="fixture")
        path = "me/todo/lists/custom%2Flist"
        with patch.object(provider, "api", side_effect=[{"wellknownListName": "none"}, None]) as api:
            provider.delete_list("custom/list")
        self.assertEqual([call.args for call in api.call_args_list], [("GET", path), ("DELETE", path)])
        for builtin in ("defaultList", "flaggedEmails"):
            with patch.object(provider, "api", return_value={"wellknownListName": builtin}) as api:
                with self.assertRaisesRegex(SyncError, "built-in"):
                    provider.delete_list("builtin")
            api.assert_called_once_with("GET", "me/todo/lists/builtin")
        with patch.object(provider, "api", side_effect=ResponseError(404, {})):
            provider.delete_list("already-removed")

    def test_ical_patch_preserves_metadata_and_alarm(self):
        original = dict(task(), id="local", title="A new title", completed_at=None)
        modified = render_ical(original)
        self.assertIn("X-EXAMPLE-METADATA:keep", modified)
        self.assertEqual(task(modified)["title"], "A new title")
        self.assertEqual(task(modified)["notes"], "Notes, preserved")
        self.assertEqual(task(modified)["reminder"], "2026-12-08T09:00:00+00:00")

    def test_ical_folding_and_completion(self):
        original = dict(task(), id="local", raw=None, title="naïve " * 36, completed=1,
                        completed_at="2026-12-08T10:00:00+00:00")
        result = render_ical(original)
        self.assertTrue(all(len(line.encode()) <= 75 for line in result.splitlines()))
        self.assertEqual(task(result)["title"], original["title"])
        self.assertEqual(task(result)["completed_at"], original["completed_at"])

    def test_ical_deleting_an_alarm(self):
        updated = dict(task(), id="local", completed_at=None, reminder=None)
        self.assertNotIn("VALARM", render_ical(updated))

    def test_caldav_rejects_an_origin_change_and_a_stale_edit(self):
        provider = CalDAV("https://example.test/dav/", "user", "test")
        with self.assertRaises(SyncError):
            provider.url("https://other.example.test/dav/")
        for endpoint in ("https://user@example.test/dav/", "https://:password@example.test/dav/"):
            with self.subTest(endpoint=endpoint), self.assertRaisesRegex(SyncError, "valid server URL"):
                CalDAV(endpoint, "user", "test")
        current = dict(task(), remote_version='"2"')
        with self.assertRaisesRegex(SyncError, "server copy changed"):
            provider.write("https://example.test/tasks/", dict(task(), deleted=0), current)

    def test_tasks_listing_only_returns_vtodo_collections(self):
        provider = CalDAV("https://example.test/dav/", "user", "test")
        responses = [
            b'''<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
            <d:response><d:href>/dav/</d:href><d:propstat><d:prop>
            <c:calendar-home-set><d:href>/cal/</d:href></c:calendar-home-set></d:prop>
            <d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>''',
            b'''<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
            <d:response><d:href>/cal/tasks/</d:href><d:propstat><d:prop>
            <d:displayname>My Tasks</d:displayname><d:resourcetype><d:collection/><c:calendar/></d:resourcetype>
            <c:supported-calendar-component-set><c:comp name="VTODO"/></c:supported-calendar-component-set>
            </d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
            <d:response><d:href>/cal/events/</d:href><d:propstat><d:prop>
            <d:displayname>Events</d:displayname><d:resourcetype><d:collection/><c:calendar/></d:resourcetype>
            <c:supported-calendar-component-set><c:comp name="VEVENT"/></c:supported-calendar-component-set>
            </d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>''',
        ]
        with patch.object(provider, "fetch", side_effect=[(data, {}) for data in responses]):
            self.assertEqual(provider.lists(), [("https://example.test/cal/tasks/", "My Tasks")])

    def test_caldav_creates_a_vtodo_collection_under_the_calendar_home(self):
        provider = CalDAV("https://example.test/dav/", "user", "test")
        home = b'''<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
            <d:response><d:href>/dav/</d:href><d:propstat><d:prop>
            <c:calendar-home-set><d:href>/cal/</d:href></c:calendar-home-set></d:prop>
            <d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>'''
        with patch.object(provider, "fetch", side_effect=[(home, {}), (b"", {})]) as fetch:
            href, name = provider.create_list("Travel & tickets")
        self.assertTrue(href.startswith("https://example.test/cal/"))
        method, target, payload, _ = fetch.call_args.args
        self.assertEqual((method, target), ("MKCALENDAR", href))
        tree = ET.fromstring(payload)
        self.assertEqual(tree.findtext(".//{DAV:}displayname"), name)
        self.assertEqual(tree.find(".//{urn:ietf:params:xml:ns:caldav}comp").get("name"), "VTODO")

    def test_caldav_only_deletes_a_confirmed_task_only_collection(self):
        provider = CalDAV("https://example.test/dav/", "user", "test")
        href = "/cal/tasks/"
        target = "https://example.test" + href
        kind = ET.fromstring('<d:resourcetype xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                             '<d:collection/><c:calendar/></d:resourcetype>')
        components = ET.fromstring('<c:supported-calendar-component-set xmlns:c="urn:ietf:params:xml:ns:caldav">'
                                   '<c:comp name="VTODO"/></c:supported-calendar-component-set>')
        rows = [(href, {kind.tag: kind, components.tag: components})]
        with patch.object(provider, "propfind", return_value=rows), patch.object(provider, "fetch", return_value=(b"", {})) as fetch:
            provider.delete_list(target)
        fetch.assert_called_once_with("DELETE", target, headers={"Depth": "infinity"})

        with patch.object(provider, "propfind", return_value=rows), patch.object(provider, "fetch", return_value=(b"partial", {})):
            with self.assertRaisesRegex(SyncError, "entire list"):
                provider.delete_list(target)

        ET.SubElement(components, "{urn:ietf:params:xml:ns:caldav}comp", name="VEVENT")
        with patch.object(provider, "propfind", return_value=rows), patch.object(provider, "fetch") as fetch:
            with self.assertRaisesRegex(SyncError, "task-only"):
                provider.delete_list(target)
        fetch.assert_not_called()

    def test_microsoft_patch_does_not_replace_unchanged_html_notes(self):
        original = graph_task({"id": "test", "title": "Train", "body": {"contentType": "html", "content": "<p>Return</p>"}})
        change = dict(original, completed=1)
        self.assertEqual(graph_fields(change), {"status": "completed"})
