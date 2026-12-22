import logging
import os
import sys
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from math import ceil
from pathlib import Path
from time import time
from uuid import UUID

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_foreign("cairo")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from . import APP_ID, VERSION, online_accounts
from .providers import CalDAV, Microsoft, SyncError, SyncStopped, microsoft_sign_in
from .recurrence import RepeatError
from .store import DEFAULT_DUE_NOTIFICATION_TIME, LIST_COLORS, Store, new_id
from .sync import check_microsoft_access, clear_secret, make_provider, save_secret
from .sync import sync_account, sync_accounts, sync_retry_at, verify_migration
from .sync_log import LOG, configure_sync_log, log_unexpected
from .sync_status import SyncStatusDialog
from .window import CSS, Window, box, icon_button, label, margins, scrolled


THEMES = (Adw.ColorScheme.DEFAULT, Adw.ColorScheme.FORCE_LIGHT, Adw.ColorScheme.FORCE_DARK)
SYNC_INTERVAL = 300


def microsoft_client_id():
    override = os.environ.get("CUE_MICROSOFT_CLIENT_ID", "").strip()
    if not override:
        try:
            override = Path(__file__).with_name("microsoft-client-id").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return ""
    try:
        return str(UUID(override))
    except ValueError:
        return ""


class Application(Adw.Application):
    def __init__(self, demo=False):
        super().__init__(application_id=APP_ID + (".Demo" if demo else ""),
                         flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.add_main_option("background", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Start reminder and sync processing without opening a window", None)
        self.add_main_option("demo", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Show sample tasks using a temporary library", None)
        self.window = None
        self.store = None
        self.sample_dir = None
        self.held_for_background = False
        self.busy = False
        self.stopping = False
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cue-sync")
        self.queued_jobs = deque()
        self.pending_list_deletions = set()
        self.sign_in_cancelled = None
        self.sync_source = 0
        self.retry_source = 0
        self.periodic_sync_at = 0
        self.scheduled_sync_at = 0
        self.retry_sync_at = 0
        self.sync_cancelled = None
        self.sync_paused = False
        self.sync_progress = None
        self.sync_dialog = None
        self.sync_messages = {}
        self.account_group = None
        self.account_rows = {}
        self.removing_accounts = set()
        self.notification_ids = set()
        self.styled = False
        self.sync_log_path = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        GLib.set_application_name("Cue")
        self.action("preferences", self.preferences)
        self.action("accounts", self.accounts)
        self.action("new-list", self.new_list)
        self.action("delete-list", self.delete_list, "s")
        self.action("list-color", self.list_color, "s")
        self.action("toggle-list-hidden", self.toggle_list_hidden, "s")
        self.action("toggle-list-favorite", self.toggle_list_favorite, "s")
        self.action("search", lambda: self.present().focus_search())
        self.action("sync-status", self.show_sync_status)
        hidden = Gio.SimpleAction.new_stateful("show-hidden-lists", None, GLib.Variant("b", False))
        hidden.connect("change-state", self.show_hidden_lists)
        self.add_action(hidden)
        self.action("sync", lambda: self.sync(manual=True))
        self.action("about", self.about)
        self.action("quit", self.quit_cue)
        self.action("open-task", self.open_task, "s")
        self.action("complete-task", self.complete_task, "s")
        self.action("snooze-task", self.snooze_task, "s")
        self.set_accels_for_action("app.quit", ["<Primary>q"])
        self.set_accels_for_action("app.sync", ["<Primary>r"])
        self.set_accels_for_action("app.search", ["<Primary>f"])
        self.set_accels_for_action("app.preferences", ["<Primary>comma"])
        self.appearance = Adw.StyleManager.get_default()
        self.appearance.connect("notify::dark", self.theme_changed)

    def initialize(self, demo=False):
        if self.store:
            return
        if demo:
            import tempfile
            self.sample_dir = tempfile.TemporaryDirectory(prefix="cue-demo-")
            self.store = Store(Path(self.sample_dir.name) / "tasks.sqlite3")
            self.seed_demo()
        else:
            self.store = Store()
        try:
            self.sync_log_path = configure_sync_log(
                self.store.setting("debug-sync-logging", False),
                directory=self.sample_dir.name if self.sample_dir else None,
            )
        except OSError as error:
            logging.warning("Could not open the Cue sync log (%s)", type(error).__name__)
        self.apply_theme()
        self.update_background()
        GLib.timeout_add_seconds(12, self.tick)
        self.periodic_sync_at = time() + SYNC_INTERVAL
        GLib.timeout_add_seconds(SYNC_INTERVAL, self.periodic_sync)
        if self.store.accounts():
            self.schedule_sync(1)

    def do_command_line(self, command):
        options = command.get_options_dict()
        demo = options.contains("demo")
        if demo and self.store and not self.sample_dir:
            command.printerr_literal("Close Cue completely before opening a separate demo library.\n")
            return 1
        self.initialize(demo)
        if options.contains("background"):
            if self.held_for_background:
                self.tick()
        else:
            self.activate()
        return 0

    def do_activate(self):
        self.initialize()
        restoring = self.window is None and self.store.setting("last-task-view") is not None
        window = self.present()
        if restoring or not window.show_reminders:
            return
        reminders = [] if self.sample_dir else [item for item in self.store.active_reminders()
                                                if item["list_id"] not in window.hidden_lists]
        if reminders and not window.task_id:
            window.select_scope("reminders")
            if len(reminders) == 1:
                window.open_task(reminders[0]["id"])

    def do_shutdown(self):
        self.stopping = True
        if self.window:
            self.window.save_view()
        if self.sign_in_cancelled:
            self.sign_in_cancelled.set()
        if self.sync_cancelled:
            self.sync_cancelled.set()
        self.executor.shutdown(wait=False, cancel_futures=True)
        Adw.Application.do_shutdown(self)

    def action(self, name, handler, parameter_type=None):
        action = Gio.SimpleAction.new(name, GLib.VariantType.new(parameter_type) if parameter_type else None)

        def activated(_action, parameter):
            if parameter_type:
                handler(parameter.unpack())
            else:
                handler()

        action.connect("activate", activated)
        self.add_action(action)

    def main_menu(self):
        menu = Gio.Menu()
        for entries in [(("New List…", "new-list"), ("Accounts…", "accounts"),
                         ("Sync Status…", "sync-status"), ("Sync Now", "sync")),
                        (("Show Hidden Lists", "show-hidden-lists"),),
                        (("Preferences", "preferences"), ("About Cue", "about"), ("Quit Cue", "quit"))]:
            section = Gio.Menu()
            for name, action in entries:
                section.append(name, "app." + action)
            menu.append_section(None, section)
        return menu

    def present(self):
        self.initialize()
        if not self.styled:
            display = Gdk.Display.get_default()
            css = Gtk.CssProvider()
            css.load_from_string(CSS)
            Gtk.StyleContext.add_provider_for_display(display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            theme = Gtk.IconTheme.get_for_display(display)
            theme.add_search_path(str(Path(__file__).parent / "icons"))
            self.styled = True
        if not self.window:
            self.window = Window(self)
        self.window.present()
        return self.window

    def closing_window(self, window):
        if window is self.window:
            window.save_view()
            self.window = None
        if not self.held_for_background and self.sign_in_cancelled:
            self.sign_in_cancelled.set()

    def quit_cue(self):
        if self.window:
            self.window.flush_editor()
        self.quit()

    def open_task(self, task_id):
        window = self.present()
        task = self.store.task(task_id)
        if task and task["list_id"] not in self.pending_list_deletions:
            window.select_scope(task["list_id"])
            window.open_task(task_id)
        else:
            window.toast("This task is no longer available")

    def update_background(self):
        state = not self.sample_dir and self.store.setting("background", False)
        if state and not self.held_for_background:
            self.hold()
        elif not state and self.held_for_background:
            self.release()
        self.held_for_background = bool(state)

    def apply_theme(self):
        preference = self.store.setting("theme", 0)
        self.appearance.set_color_scheme(THEMES[preference] if preference in range(len(THEMES)) else THEMES[0])

    def theme_changed(self, manager, _property):
        if self.window:
            self.window.theme_changed(manager)

    def tick(self):
        now = datetime.now(timezone.utc)
        active = {item["id"] for item in self.store.active_reminders(now=now)}
        for task_id in self.notification_ids - active:
            self.withdraw_notification(task_id)
        tasks = [] if self.sample_dir else self.store.due_reminders(now=now)
        for task in tasks:
            task_id = task["id"]
            notice = Gio.Notification.new(task["title"])
            notice.set_icon(Gio.ThemedIcon.new(APP_ID))
            lists = {item["id"]: item["name"] for item in self.store.lists()}
            due = datetime.fromisoformat(task["notification_at"]).astimezone()
            notice.set_body(f"{lists.get(task['list_id'], 'Cue')} · Reminder at {due.strftime('%H:%M')}")
            target = GLib.Variant("s", task_id)
            notice.set_default_action_and_target("app.open-task", target)
            notice.add_button_with_target("Snooze", "app.snooze-task", target)
            notice.add_button_with_target("Complete", "app.complete-task", target)
            self.send_notification(task_id, notice)
            self.store.record_notification(task)
        changed = active != self.notification_ids
        self.notification_ids = active
        if self.window and self.window.day_stamp != date.today():
            if self.window.scope == "today":
                self.window.day = date.today()
            self.window.refresh()
        elif self.window and changed and self.window.show_reminders:
            self.window.render_sidebar()
            if self.window.scope == "reminders":
                self.window.render_tasks()
        return GLib.SOURCE_CONTINUE

    def change_task(self, task_id, changes):
        if not changes:
            return True
        try:
            self.store.edit_task(task_id, changes)
        except RepeatError as error:
            self.notify(str(error))
            if self.window:
                self.window.refresh()
            return False
        if "reminder" in changes or "completed" in changes:
            self.withdraw_notification(task_id)
        self.task_changed()
        return True

    def move_task(self, task_id, list_id):
        try:
            moved = self.store.move_task(task_id, list_id)
        except ValueError as error:
            self.notify(str(error))
            return False
        if moved:
            self.task_changed()
        return moved

    def complete_task(self, task_id):
        self.initialize()
        self.change_task(task_id, {"completed": 1})

    def snooze_task(self, task_id):
        self.initialize()
        until = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds")
        self.store.snooze(task_id, until)
        self.withdraw_notification(task_id)
        self.tick()
        if self.window:
            self.window.toast("Snoozed for 10 minutes")

    def task_changed(self):
        self.tick()
        if self.window:
            self.window.refresh()
        if self.store.accounts():
            self.schedule_sync(3)

    def notify(self, message):
        if self.window:
            self.window.toast(message)

    def run_job(self, worker, finished, *, queue=False):
        if self.busy:
            if queue:
                self.queued_jobs.append((worker, finished))
                return True
            self.notify("Cue is already syncing an account")
            return False
        self.busy = True
        self.hold()
        self.update_sync_status()

        def done(future):
            GLib.idle_add(self.finish_job, future, finished)

        self.executor.submit(worker).add_done_callback(done)
        return True

    def finish_job(self, future, finished):
        self.busy = False
        try:
            try:
                result, error = future.result(), None
            except SyncError as caught:
                result, error = None, str(caught)
            except Exception as caught:
                log_unexpected("Cue could not complete a background operation", caught)
                result, error = None, "The operation could not be completed. Check the system keyring and connection."
            if not self.stopping:
                finished(result, error)
                self.schedule_sync_retry()
                self.update_sync_status()
                self.tick()
                if self.window:
                    self.window.refresh()
        finally:
            if not self.stopping and not self.busy and self.queued_jobs:
                self.run_job(*self.queued_jobs.popleft())
            self.release()
        return GLib.SOURCE_REMOVE

    def schedule_sync(self, seconds):
        if self.sync_paused:
            return
        if self.sync_source:
            GLib.source_remove(self.sync_source)
        self.scheduled_sync_at = time() + seconds
        self.sync_source = GLib.timeout_add_seconds(seconds, self.scheduled_sync)
        self.update_sync_status()

    def periodic_sync(self):
        self.periodic_sync_at = time() + SYNC_INTERVAL
        self.sync()
        self.update_sync_status()
        return GLib.SOURCE_CONTINUE

    def scheduled_sync(self):
        self.sync_source = 0
        self.scheduled_sync_at = 0
        if self.sync_paused:
            return GLib.SOURCE_REMOVE
        if self.busy:
            self.schedule_sync(10)
        else:
            self.sync()
        return GLib.SOURCE_REMOVE

    def schedule_sync_retry(self):
        if self.retry_source:
            GLib.source_remove(self.retry_source)
            self.retry_source = 0
        self.retry_sync_at = 0
        if self.sync_paused:
            return
        deadlines = [sync_retry_at(self.store, account) for account in self.store.accounts()]
        if deadline := min((stamp for stamp in deadlines if stamp), default=0):
            delay = min(3600, max(1, ceil(deadline - time())))
            self.retry_sync_at = time() + delay
            self.retry_source = GLib.timeout_add_seconds(delay, self.retry_sync)

    def retry_sync(self):
        self.retry_source = 0
        self.retry_sync_at = 0
        if self.busy:
            self.schedule_sync(5)
        else:
            self.sync()
        return GLib.SOURCE_REMOVE

    def next_sync_at(self, accounts):
        if self.sync_paused or not accounts:
            return None
        scheduled = (self.periodic_sync_at, self.scheduled_sync_at, self.retry_sync_at)
        earliest = min((stamp for stamp in scheduled if stamp), default=None)
        if earliest is None:
            return None
        available = min(sync_retry_at(self.store, account) for account in accounts)
        return max(earliest, available, time())

    def sync(self, manual=False):
        self.initialize()
        accounts = self.store.accounts()
        if not accounts:
            if manual:
                self.notify("Add an account to sync tasks")
            return GLib.SOURCE_CONTINUE
        if self.busy:
            if manual:
                self.notify("Cue is already working on an account")
            return GLib.SOURCE_CONTINUE
        if self.sync_paused and not manual:
            return GLib.SOURCE_CONTINUE
        if manual:
            self.sync_paused = False
        if manual and not self.sync_dialog:
            self.notify("Syncing accounts…")

        self.run_sync(lambda cancel: sync_accounts(self.store, progress=self.post_sync_progress, cancelled=cancel),
                      {account["id"] for account in accounts}, manual=manual)
        return GLib.SOURCE_CONTINUE

    def run_sync(self, worker, account_ids, *, manual=False, finished=None):
        cancel = threading.Event()
        self.sync_cancelled = cancel
        self.store.set_setting("last_sync", {"state": "running", "at": time()})
        LOG.info("Sync started: %d accounts, manual=%s", len(account_ids), manual)

        def work():
            try:
                return worker(cancel)
            except SyncStopped:
                return None

        def done(result, error):
            self.sync_cancelled = None
            self.sync_progress = None
            self.sync_messages.clear()
            accounts = [account for account in self.store.accounts() if account["id"] in account_ids]
            waiting = [account["message"] for account in accounts if sync_retry_at(self.store, account)]
            issues = [account["message"] for account in accounts if account["message"] != "Up to date"]
            if cancel.is_set():
                state, message = "stopped", "Sync stopped. Choose Sync Now to resume."
            elif error or len(issues) > len(waiting):
                state, message = "failed", error or "Some accounts couldn’t finish syncing."
            elif waiting:
                state, message = "waiting", waiting[0]
            else:
                state, message = "complete", "Accounts are up to date."
            self.store.set_setting("last_sync", {"state": state, "message": message, "at": time()})
            LOG.info("Sync finished: %s", state)
            if error:
                LOG.warning("Sync job failed: %s", error)
            self.update_account_statuses()
            if (manual or cancel.is_set()) and not self.sync_dialog:
                self.notify(message)
            if finished and not cancel.is_set():
                finished(result, error)

        self.run_job(work, done)

    def stop_sync(self):
        if not (self.sync_cancelled or self.retry_source):
            return
        self.sync_paused = True
        if self.sync_cancelled:
            self.sync_cancelled.set()
        else:
            self.store.set_setting("last_sync", {"state": "stopped", "at": time(),
                                                  "message": "Sync stopped. Choose Sync Now to resume."})
        self.schedule_sync_retry()
        self.update_sync_status()

    def show_sync_status(self):
        if self.sync_dialog is None:
            self.sync_dialog = SyncStatusDialog(self)
            self.sync_dialog.connect("closed", lambda *_: setattr(self, "sync_dialog", None))
            self.sync_dialog.present(self.present())

    def has_sync_issues(self):
        accounts = self.store.accounts()
        if not accounts:
            return False
        state = self.store.setting("last_sync", {}).get("state")
        if state in ("failed", "waiting", "running"):
            return True
        normal_messages = ("", "Up to date", "Waiting to sync", "Sync stopped")
        return (any(account["message"] and account["message"] not in normal_messages for account in accounts)
                or self.store.has_task_sync_errors())

    def update_sync_status(self):
        if self.window:
            self.window.update_sync_indicator()
        if self.sync_dialog:
            self.sync_dialog.update()

    def post_sync_progress(self, progress):
        GLib.idle_add(self.show_sync_progress, progress)

    def show_sync_progress(self, progress):
        if self.stopping or not self.sync_cancelled:
            return GLib.SOURCE_REMOVE
        self.sync_progress = progress
        if progress.message is None:
            self.sync_messages.pop(progress.account_id, None)
        else:
            self.sync_messages[progress.account_id] = progress.message
        self.update_account_statuses()
        self.update_sync_status()
        if progress.refresh and self.window:
            self.window.refresh()
        return GLib.SOURCE_REMOVE

    def confirm_delete(self, task_id, title):
        task = self.store.task(task_id)
        if not task:
            return
        descendants = self.store.descendant_count(task_id)
        description = title
        if descendants:
            description += f"\n\nThis also deletes {descendants} {'subtask' if descendants == 1 else 'subtasks'}."
        dialog = Adw.AlertDialog(heading="Delete Task?", body=description)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("cancel")

        def confirmed(_dialog, response):
            if response == "delete":
                self.store.delete_task(task_id)
                self.withdraw_notification(task_id)
                if self.window:
                    if task["parent_id"] and self.store.task(task["parent_id"]):
                        self.window.open_task(task["parent_id"])
                    else:
                        self.window.close_details()
                self.task_changed()

        dialog.connect("response", confirmed)
        dialog.present(self.present())

    def about(self):
        dialog = Adw.AboutDialog(application_name="Cue", application_icon=APP_ID, version=VERSION,
                                 comments="A native GNOME task manager.", artists=["Launcher artwork: Tasks.org"])
        dialog.add_link("Tasks.org launcher artwork", "https://github.com/tasks/tasks/blob/main/graphics/icon.svg")
        dialog.present(self.present())

    def preferences(self):
        dialog = Adw.PreferencesDialog(title="Preferences")
        page = Adw.PreferencesPage(title="General")
        general = Adw.PreferencesGroup(title="Appearance")
        appearance = Adw.ComboRow(title="Color Scheme", selected=self.store.setting("theme", 0),
                                  model=Gtk.StringList.new(["Follow System", "Light", "Dark"]))
        general.add(appearance)
        appearance.connect("notify::selected", lambda row, _: self.save_theme(row.get_selected()))
        indicator = Adw.SwitchRow(title="Show Sync Indicator", subtitle="Show sync progress and warnings in the header.",
                                  active=self.store.setting("show-sync-indicator", True))
        general.add(indicator)
        indicator.connect("notify::active", lambda row, _: self.set_sync_indicator(row.get_active()))
        timeline = Adw.SwitchRow(
            title="Show List Timeline",
            subtitle="Show a vertical timeline and indent task groups in selected lists.",
            active=self.store.setting("show-list-timeline", True),
        )
        general.add(timeline)
        timeline.connect("notify::active", lambda row, _:
                         self.set_task_display("show-list-timeline", row.get_active()))
        page.add(general)
        task_views = Adw.PreferencesGroup(title="Task Views")
        for key, title, subtitle, default in (
            ("unscheduled-first", "Show Unscheduled Tasks First",
             "Place tasks without a due date before dated tasks.", True),
            ("show-week-month-groups", "Show Week and Month Groups",
             "Group selected-list tasks into This week and This month sections.", True),
            ("show-reminders-view", "Show Reminders View",
             "Show the sidebar view when there are active reminders.", True),
            ("show-overdue-view", "Show Overdue View",
             "Add a sidebar view for overdue tasks.", False),
            ("show-unscheduled-view", "Show Unscheduled View",
             "Add a sidebar view for tasks without a due date.", False),
        ):
            option = Adw.SwitchRow(title=title, subtitle=subtitle, active=self.store.setting(key, default))
            option.connect("notify::active", lambda row, _, setting=key:
                           self.set_task_display(setting, row.get_active()))
            task_views.add(option)
        page.add(task_views)
        notifications = Adw.PreferencesGroup(title="Notifications")
        due_notice = Adw.SwitchRow(title="Notify on the Due Date",
                                   subtitle="Notify when a dated task has no reminder of its own.",
                                   active=self.store.setting("notify-on-due-date", False))
        due_notice.connect("notify::active", lambda row, _: self.set_due_notifications(row.get_active()))
        notifications.add(due_notice)
        notice_time = Adw.EntryRow(
            title="Due Date Notification Time (HH:MM)", show_apply_button=True,
            text=self.store.setting("due-date-notification-time", DEFAULT_DUE_NOTIFICATION_TIME),
        )
        notice_time.connect("apply", self.save_due_notification_time)
        notice_time.connect("entry-activated", self.save_due_notification_time)
        notifications.add(notice_time)
        page.add(notifications)
        running = Adw.PreferencesGroup(title="Background")
        keep = Adw.SwitchRow(title="Keep Running After Closing the Window",
                             subtitle="Continue syncing and delivering reminders.",
                             active=self.store.setting("background", False))
        login = Adw.SwitchRow(title="Start at Login", subtitle="Start Cue in the background when you sign in.",
                              active=self.store.setting("autostart", False))
        if self.sample_dir:
            keep.set_sensitive(False)
            login.set_sensitive(False)
        running.add(keep)
        running.add(login)
        page.add(running)
        diagnostics = Adw.PreferencesGroup(title="Sync Diagnostics")
        debug = Adw.SwitchRow(title="Debug Sync Logging", subtitle="Record additional details about sync requests.",
                              active=self.store.setting("debug-sync-logging", False))
        debug.connect("notify::active", lambda row, _: self.set_debug_logging(row.get_active()))
        diagnostics.add(debug)
        log = Adw.ActionRow(title="Open Sync Log", activatable=True)
        log.add_suffix(Gtk.Image(icon_name="document-open-symbolic"))
        log.connect("activated", lambda *_: self.open_sync_log())
        diagnostics.add(log)
        page.add(diagnostics)
        dialog.add(page)
        keep.connect("notify::active", lambda row, _: self.set_background(row.get_active(), login))
        login.connect("notify::active", lambda row, _: self.autostart(row.get_active(), keep))
        dialog.present(self.present())

    def set_debug_logging(self, enabled):
        self.store.set_setting("debug-sync-logging", enabled)
        LOG.setLevel(logging.DEBUG if enabled else logging.INFO)
        LOG.info("Debug sync logging %s", "enabled" if enabled else "disabled")

    def open_sync_log(self):
        if self.sync_log_path is None:
            self.notify("Cue couldn’t create the sync log.")
            return
        try:
            Gio.AppInfo.launch_default_for_uri(self.sync_log_path.as_uri(), None)
        except GLib.Error:
            self.notify("Cue couldn’t open the sync log.")

    def save_theme(self, theme):
        self.store.set_setting("theme", theme)
        self.apply_theme()

    def set_sync_indicator(self, enabled):
        self.store.set_setting("show-sync-indicator", enabled)
        self.update_sync_status()

    def set_task_display(self, setting, enabled):
        self.store.set_setting(setting, enabled)
        if self.window:
            self.window.refresh()

    def set_due_notifications(self, enabled):
        self.store.set_setting("notify-on-due-date", enabled)
        self.tick()

    def save_due_notification_time(self, row):
        try:
            time = datetime.strptime(row.get_text().strip(), "%H:%M").strftime("%H:%M")
        except ValueError:
            row.add_css_class("error")
            self.notify("Enter a notification time in HH:MM format.")
            return
        self.store.set_setting("due-date-notification-time", time)
        row.remove_css_class("error")
        row.set_text(time)
        self.tick()

    def set_background(self, value, login):
        self.store.set_setting("background", value)
        self.update_background()
        if not value and login.get_active():
            login.set_active(False)

    def autostart(self, value, keep):
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        path = config / "autostart" / f"{APP_ID}.desktop"
        try:
            if value:
                executable = Path(sys.executable)
                root = Path(__file__).resolve().parent.parent
                launcher = root / "cue-launch"
                if launcher.is_file():
                    # The desktop entry launches Python explicitly for a source checkout.
                    command = f'{desktop_argument(executable)} {desktop_argument(launcher)} --background'
                else:
                    installed = root.parent.parent / "bin" / "cue"
                    command = f"{desktop_argument(installed) if installed.is_file() else 'cue'} --background"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("[Desktop Entry]\nType=Application\nName=Cue\n"
                                f"Icon={APP_ID}\nExec={command}\nNoDisplay=true\n", encoding="utf-8")
                keep.set_active(True)
            else:
                path.unlink(missing_ok=True)
            self.store.set_setting("autostart", bool(value))
        except OSError:
            self.notify("Cue could not update the login setting")

    def new_list(self, account=None):
        dialog = Adw.AlertDialog(heading="New List", body=(account["username"] or account["name"])
                                 if account else "On This Device")
        entry = Adw.EntryRow(title="List Name")
        group = Adw.PreferencesGroup()
        group.add(entry)
        dialog.set_extra_child(group)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("create", "Create")
        dialog.set_default_response("create")
        dialog.set_response_enabled("create", False)
        dialog.set_response_appearance("create", Adw.ResponseAppearance.SUGGESTED)
        entry.connect("changed", lambda row: dialog.set_response_enabled("create", bool(row.get_text().strip())))

        def response(_dialog, result):
            if result != "create":
                return
            name = entry.get_text().strip()
            if account is None:
                self.present().select_scope(self.store.add_list(name))
                return

            def create():
                current = next((item for item in self.store.accounts() if item["id"] == account["id"]), None)
                if current is None:
                    raise SyncError("This account was removed from Cue.")
                remote_id, remote_name = make_provider(current).create_list(name)
                return self.store.upsert_remote_list(current["id"], remote_id, remote_name)

            def created(list_id, error):
                if not self.window:
                    return
                if error:
                    self.account_notice("Couldn’t Create List", error, ())
                else:
                    self.window.select_scope(list_id)

            self.notify("Creating list…")
            self.run_job(create, created, queue=True)

        dialog.connect("response", response)
        dialog.present(self.present())

    def delete_list(self, list_id):
        current = self.store.list(list_id)
        if current is None or self.window is None or list_id in self.pending_list_deletions:
            return
        name = current["name"]
        location = "from the account and synced devices" if current["account_id"] else "from this device"
        dialog = Adw.AlertDialog(heading="Delete List?",
                                 body=f'Type “{name}” to permanently delete the list and all its tasks {location}.')
        entry = Adw.EntryRow(title="List Name")
        group = Adw.PreferencesGroup()
        group.add(entry)
        dialog.set_extra_child(group)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("delete", "Delete")
        dialog.set_close_response("cancel")
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_response_enabled("delete", False)
        entry.connect("changed", lambda row: dialog.set_response_enabled("delete", row.get_text() == name))

        def confirmed(_dialog, response):
            if response != "delete" or entry.get_text() != name or list_id in self.pending_list_deletions:
                return

            def remove():
                latest = self.store.list(list_id)
                if latest is None:
                    return
                if any(latest[key] != current[key] for key in ("name", "account_id", "remote_id")):
                    raise SyncError("The list changed. Reopen its menu to review the current list.")
                if account_id := latest["account_id"]:
                    account = next((item for item in self.store.accounts() if item["id"] == account_id), None)
                    if account is None or not latest["remote_id"]:
                        raise SyncError("Cue could not find this list on the account.")
                    make_provider(account).delete_list(latest["remote_id"])
                self.store.delete_list(list_id)

            def removed(_result, error):
                self.pending_list_deletions.discard(list_id)
                if error:
                    heading = "Couldn’t Delete List"
                    message = f'“{name}”\n\n{error}'
                    if self.window:
                        self.account_notice(heading, message, (self.window,))
                    else:
                        notice = Gio.Notification.new(heading)
                        notice.set_body(message)
                        self.send_notification(f"delete-list-{list_id}", notice)
                else:
                    self.notify(f'Deleted “{name}”.')

            if self.window:
                self.window.flush_editor()
            self.pending_list_deletions.add(list_id)
            if self.window:
                self.window.refresh()
            self.notify("Deleting list…")
            self.run_job(remove, removed, queue=True)

        dialog.connect("response", confirmed)
        dialog.present(self.window)

    def list_color(self, list_id):
        window = self.present()
        current = window.lists_by_id.get(list_id)
        if current is None:
            return
        dialog = Adw.AlertDialog(heading="List Color", body=current["name"])
        colors = Adw.ComboRow(title="Color", model=Gtk.StringList.new(LIST_COLORS), selected=current["color"])
        factory = Gtk.SignalListItemFactory()

        def setup(_factory, item):
            swatch = box(spacing=8)
            swatch.append(Gtk.Box(valign=Gtk.Align.CENTER))
            swatch.append(label())
            item.set_child(swatch)

        def bind(_factory, item):
            name = item.get_item().get_string()
            swatch = item.get_child()
            swatch.get_first_child().set_css_classes(["cue-list-dot", f"cue-c{LIST_COLORS.index(name)}"])
            swatch.get_last_child().set_label(name)

        factory.connect("setup", setup)
        factory.connect("bind", bind)
        colors.set_factory(factory)
        group = Adw.PreferencesGroup()
        group.add(colors)
        dialog.set_extra_child(group)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("save", "Save")
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_close_response("cancel")

        def response(_dialog, result):
            if result == "save":
                self.store.set_list_color(current["id"], colors.get_selected())
                window.refresh()

        dialog.connect("response", response)
        dialog.present(window)

    def show_hidden_lists(self, action, state):
        action.set_state(state)
        if self.window:
            self.window.refresh()

    def toggle_list_hidden(self, list_id):
        window = self.window
        if window is None or list_id not in window.lists_by_id:
            return
        hidden = list_id not in window.hidden_lists
        self.store.set_list_hidden(list_id, hidden)
        if hidden and (task := window.tasks_by_id.get(window.task_id)) and task["list_id"] == list_id:
            window.close_details()
        window.refresh()

    def toggle_list_favorite(self, list_id):
        window = self.window
        if window and (item := window.lists_by_id.get(list_id)):
            self.store.set_list_favorite(list_id, not item["favorite"])
            window.refresh()

    def accounts(self):
        if self.account_group is not None:
            return
        dialog = Adw.PreferencesDialog(title="Accounts")
        page = Adw.PreferencesPage(title="Accounts")
        group = Adw.PreferencesGroup()
        self.account_group = group
        for account in self.store.accounts():
            row = Adw.ActionRow(title=GLib.markup_escape_text(account["name"]), subtitle_lines=3)
            self.account_rows[account["id"]] = row
            options = box(spacing=4)
            if account["kind"] == "microsoft":
                migrate = Gtk.Button(label="Migrate…", valign=Gtk.Align.CENTER)
                migrate.connect("clicked", lambda _button, identifier=account["id"]: self.migrate(identifier, dialog))
                options.append(migrate)
            edit = "Open GNOME Settings" if account["endpoint"].startswith(online_accounts.ACCOUNT_PREFIX) else "Update Credentials"
            options.append(icon_button("document-edit-symbolic", edit,
                                       lambda _button, item=account: self.add_account(item, dialog)))
            options.append(icon_button("edit-delete-symbolic", "Remove from Cue",
                                       lambda _button, item=account: self.remove_account(item, dialog)))
            options.set_valign(Gtk.Align.CENTER)
            row.add_suffix(options)
            group.add(row)
        add = Adw.ActionRow(title="Add Account…", activatable=True)
        add.add_prefix(Gtk.Image(icon_name="list-add-symbolic"))
        add.connect("activated", lambda *_: self.add_account(parent=dialog))
        group.add(add)
        page.add(group)
        dialog.add(page)

        def closed(*_args):
            self.account_rows.clear()
            self.account_group = None

        dialog.connect("closed", closed)
        self.update_account_statuses()
        dialog.present(self.present())

    def update_account_statuses(self):
        if not self.account_rows:
            return
        accounts = {item["id"]: item for item in self.store.accounts()}
        for account_id, row in list(self.account_rows.items()):
            account = accounts.get(account_id)
            if account is None:
                self.account_group.remove(row)
                del self.account_rows[account_id]
                continue
            removing = account_id in self.removing_accounts
            message = "Removing from Cue…" if removing else self.sync_messages.get(account_id, account["message"])
            subtitle = "\n".join(part for part in (account["username"], message) if part)
            row.set_subtitle(GLib.markup_escape_text(subtitle))
            row.set_sensitive(not removing)

    def remove_account(self, account, parent):
        dialog = Adw.AlertDialog(heading="Remove Account from Cue?",
            body="Keep a local copy to retain this account’s downloaded tasks and unsynced changes on this device.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("keep", "Keep Local Copy")
        dialog.add_response("remove", "Remove from Cue")
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("cancel")
        account_id = account["id"]

        def confirmed(_dialog, response):
            if response not in ("keep", "remove"):
                return
            self.removing_accounts.add(account_id)
            self.update_account_statuses()

            def remove():
                self.store.remove_account(account_id, keep_local=response == "keep")
                if not account["endpoint"].startswith(online_accounts.ACCOUNT_PREFIX):
                    try:
                        clear_secret(account_id)
                    except GLib.Error:
                        return "Account removed. Cue couldn’t clear its saved credentials from the keyring."

            def removed(warning, error):
                self.removing_accounts.discard(account_id)
                self.update_account_statuses()
                if error:
                    self.account_notice("Couldn’t Remove Account", error, (parent,) if parent.get_root() else ())
                else:
                    self.notify(warning or ("Account removed. Tasks kept on this device."
                                            if response == "keep" else "Account removed from Cue."))

            self.run_job(remove, removed, queue=True)

        dialog.connect("response", confirmed)
        dialog.present(parent)

    def add_account(self, existing=None, parent=None):
        if self.sample_dir:
            self.notify("Accounts are disabled in the demo library")
            return
        surrounding = (parent,) if parent else ()
        if existing:
            if existing["kind"] == "microsoft":
                endpoint = existing["endpoint"]
                if endpoint.startswith(online_accounts.ACCOUNT_PREFIX):
                    try:
                        online_accounts.open_microsoft_settings(endpoint.removeprefix(online_accounts.ACCOUNT_PREFIX))
                    except SyncError as error:
                        self.account_notice("Microsoft To Do", str(error), surrounding)
                else:
                    self.connect_microsoft(endpoint, surrounding, existing)
            else:
                self.add_dav_account(existing["kind"], surrounding, existing)
            return

        picker = Adw.PreferencesDialog(title="Add Account")
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup()
        dialogs = (picker, *surrounding)
        client_id = microsoft_client_id() or self.store.setting("microsoft_client_id", "")
        for title, subtitle, icon, activate in (
            ("Tasks.org Cloud", "Connect with a Tasks.org app password", "folder-remote-symbolic",
             lambda: self.add_dav_account("tasksorg", dialogs)),
            ("CalDAV", "Connect to a CalDAV task server", "network-server-symbolic",
             lambda: self.add_dav_account("caldav", dialogs)),
            ("Microsoft To Do", "Sign in with a work, school, or personal account" if client_id else
             "Sign in through GNOME Online Accounts", "go-next-symbolic",
             lambda: self.connect_microsoft(client_id, dialogs) if client_id else self.choose_online_microsoft(dialogs)),
        ):
            row = Adw.ActionRow(title=title, subtitle=subtitle, activatable=True)
            row.add_suffix(Gtk.Image(icon_name=icon))
            row.connect("activated", lambda _, action=activate: action())
            group.add(row)
        page.add(group)
        picker.add(page)
        picker.present(parent or self.present())

    def account_notice(self, heading, body, dialogs):
        notice = Adw.AlertDialog(heading=heading, body=body)
        notice.add_response("close", "Close")
        notice.set_close_response("close")
        notice.present(dialogs[0] if dialogs else self.present())

    def choose_online_microsoft(self, dialogs):
        if self.busy:
            self.notify("Wait for the current sync to finish and try again.")
            return
        try:
            goa = online_accounts.goa_library()
        except SyncError as error:
            self.account_notice("Microsoft To Do", str(error), dialogs)
            return
        cancellable = Gio.Cancellable()
        handler = dialogs[0].connect("closed", lambda *_: cancellable.cancel())

        def loaded(_source, result, *_args):
            dialogs[0].disconnect(handler)
            if cancellable.is_cancelled() or not self.window:
                return
            try:
                client = goa.Client.new_finish(result)
            except GLib.Error:
                self.account_notice("Couldn’t Open GNOME Online Accounts",
                                    "Check that GNOME Online Accounts is available in this session.", dialogs)
                return
            accounts = online_accounts.microsoft_accounts(client)
            if not accounts:
                self.wait_for_online_microsoft(client, dialogs)
                return

            picker = Adw.PreferencesDialog(title="Microsoft To Do")
            page = Adw.PreferencesPage()
            group = Adw.PreferencesGroup(title="GNOME Online Accounts")
            surrounding = (picker, *dialogs)

            def activate(_row, obj):
                if online_accounts.ready_to_sync(obj):
                    self.link_online_microsoft(obj, surrounding)
                else:
                    self.wait_for_online_microsoft(client, surrounding, obj.get_account().props.id)

            for obj in accounts:
                account = obj.get_account()
                subtitle = ("Load its Microsoft To Do lists" if online_accounts.ready_to_sync(obj)
                            else "Check sign-in and Calendar access in GNOME Settings")
                row = Adw.ActionRow(title=GLib.markup_escape_text(account.props.presentation_identity or "Microsoft 365"),
                                    subtitle=subtitle, activatable=True)
                row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
                row.connect("activated", activate, obj)
                group.add(row)
            add = Adw.ActionRow(title="Sign In to Another Account…", activatable=True)
            add.add_prefix(Gtk.Image(icon_name="list-add-symbolic"))
            add.connect("activated", lambda *_: self.wait_for_online_microsoft(client, surrounding))
            group.add(add)
            page.add(group)
            picker.add(page)
            picker.present(dialogs[0])

        goa.Client.new(cancellable, loaded)

    def wait_for_online_microsoft(self, client, dialogs, account_id=None):
        previous = {obj.get_account().props.id for obj in online_accounts.microsoft_accounts(client)}
        notice = Adw.AlertDialog(heading="Sign In through GNOME",
            body="Complete Microsoft sign-in in GNOME Online Accounts and leave Calendars enabled. "
                 "Cue will load your To Do lists once the account is ready.")
        notice.add_response("cancel", "Cancel")
        notice.set_close_response("cancel")
        handlers = []

        def stop(*_args):
            while handlers:
                client.disconnect(handlers.pop())

        def account_changed(_client, obj):
            account = obj.get_account()
            if not account or account.props.provider_type != online_accounts.MICROSOFT_PROVIDER or account.props.is_temporary:
                return
            identifier = account.props.id
            if (account_id is None and identifier in previous) or (account_id is not None and identifier != account_id):
                return
            if online_accounts.ready_to_sync(obj):
                stop()
                notice.close()
                self.link_online_microsoft(obj, dialogs)

        handlers.extend(client.connect(signal, account_changed) for signal in ("account-added", "account-changed"))
        notice.connect("closed", stop)
        notice.present(dialogs[0])
        try:
            online_accounts.open_microsoft_settings(account_id)
        except SyncError as error:
            stop()
            notice.set_heading("Couldn’t Open GNOME Settings")
            notice.set_body(str(error))
            notice.set_response_label("cancel", "Close")

    def link_online_microsoft(self, obj, dialogs):
        if self.busy:
            self.notify("Microsoft sign-in is ready. Cue will load its tasks after the current sync.")

            def when_idle():
                if self.stopping or not self.window or dialogs[0].get_root() is None:
                    return GLib.SOURCE_REMOVE
                if self.busy:
                    return GLib.SOURCE_CONTINUE
                self.link_online_microsoft(obj, dialogs)
                return GLib.SOURCE_REMOVE

            GLib.timeout_add_seconds(1, when_idle)
            return
        account = obj.get_account()
        identifier = account.props.id
        endpoint = online_accounts.ACCOUNT_PREFIX + identifier
        username = account.props.presentation_identity or ""
        progress = Adw.AlertDialog(heading="Connecting Microsoft To Do", body="Checking access to your To Do lists…")
        progress.add_response("cancel", "Cancel")
        progress.set_close_response("cancel")
        cancel = threading.Event()
        progress.connect("closed", lambda *_: cancel.set())

        def link():
            linked = next((item for item in self.store.accounts()
                           if item["kind"] == "microsoft" and item["endpoint"] == endpoint), None)
            candidate = linked or dict(id=new_id(), kind="microsoft", name="Microsoft To Do", endpoint=endpoint,
                                       username=username)
            provider = online_accounts.microsoft_provider(identifier)
            try:
                remote_lists = check_microsoft_access(self.store, candidate, provider)
            except SyncError as error:
                if getattr(error, "status", None) == 403:
                    raise SyncError("Microsoft didn’t grant access to To Do through this GNOME online account.") from None
                raise
            if cancel.is_set():
                raise SyncError("Sign-in was cancelled.")
            if linked is None:
                self.store.add_account(candidate["id"], "microsoft", candidate["name"], endpoint, username)
            return candidate, provider, remote_lists

        def done(result, error):
            if error:
                if not cancel.is_set():
                    progress.set_heading("Couldn’t Connect Microsoft To Do")
                    progress.set_body(error)
                    progress.set_response_label("cancel", "Close")
                return
            progress.close()
            self.load_microsoft_tasks(*result, dialogs)

        progress.present(dialogs[0])
        self.run_job(link, done)

    def connect_microsoft(self, client_id, dialogs, existing=None):
        if self.busy:
            self.notify("Wait for the current sync to finish and try again.")
            return
        account_id = existing["id"] if existing else new_id()
        name = existing["name"] if existing else "Microsoft To Do"
        account = existing or dict(id=account_id, kind="microsoft", name=name, endpoint=client_id, username="")
        progress = Adw.AlertDialog(heading="Sign In with Microsoft",
                                   body="Continue in your browser. Cue will load your tasks when you return.")
        progress.add_response("cancel", "Cancel")
        progress.set_close_response("cancel")
        cancel = threading.Event()
        self.sign_in_cancelled = cancel
        progress.connect("closed", lambda *_: cancel.set() if self.sign_in_cancelled is cancel else None)

        def open_browser(uri):
            def launch():
                if not cancel.is_set():
                    try:
                        Gio.AppInfo.launch_default_for_uri(uri, None)
                    except GLib.Error:
                        progress.set_body("Cue couldn’t open your default browser.")
                        cancel.set()
                return GLib.SOURCE_REMOVE
            GLib.idle_add(launch)

        def authorize():
            tokens = microsoft_sign_in(client_id, open_browser, cancel)
            refresh = tokens.get("refresh_token")
            access = tokens.get("access_token")
            if not refresh or not access:
                raise SyncError("Microsoft did not grant the access Cue needs to sync tasks.")
            provider = Microsoft(client_id, refresh, lambda token: save_secret(account_id, name, token),
                                 access_token=access)
            remote_lists = check_microsoft_access(self.store, account, provider)
            if cancel.is_set():
                raise SyncError("Sign-in was cancelled.")
            save_secret(account_id, name, refresh)
            if not existing:
                self.store.add_account(account_id, "microsoft", name, client_id, "")
            return account, provider, remote_lists

        def signed_in(result, error):
            self.sign_in_cancelled = None
            if error:
                if not cancel.is_set():
                    progress.set_heading("Couldn’t Sign In to Microsoft")
                    progress.set_body(error)
                    progress.set_response_label("cancel", "Close")
                return
            progress.close()
            self.load_microsoft_tasks(*result, dialogs)

        progress.present(dialogs[0] if dialogs else self.present())
        self.run_job(authorize, signed_in)

    def load_microsoft_tasks(self, account, provider, remote_lists, dialogs):
        for dialog in dialogs:
            dialog.close()
        started_in = self.window.scope if self.window else None
        if self.window:
            self.window.present()
        if remote_lists is not None:
            self.notify("Signed in. Loading your Microsoft To Do lists…")

        def load(cancel):
            return sync_account(self.store, account, provider=provider, remote_lists=remote_lists,
                                progress=self.post_sync_progress, cancelled=cancel)

        def loaded(data, error):
            if error:
                self.notify(error)
                return
            list_ids, message = data
            if self.window and list_ids and self.window.scope == started_in and not self.window.task_id:
                populated = {item["list_id"] for item in self.store.tasks() if not item["parent_id"]}
                first_list = next((key for key in list_ids if key in populated), list_ids[0])
                self.window.select_scope(first_list)
            self.notify("Microsoft To Do lists are ready" if message == "Up to date" and list_ids else
                        "No Microsoft To Do lists were returned" if message == "Up to date" else message)

        self.run_sync(load, {account["id"]}, finished=loaded)

    def add_dav_account(self, kind, dialogs, existing=None):
        tasks_cloud = kind == "tasksorg"
        provider_name = "Tasks.org Cloud" if tasks_cloud else "CalDAV"
        dialog = Adw.Dialog(title="Update Credentials" if existing else f"Add {provider_name}", content_width=470)
        layout = Adw.ToolbarView()
        layout.add_top_bar(Adw.HeaderBar())
        content = margins(box(True, 12), 18)
        form = scrolled(content)
        form.set_propagate_natural_height(True)
        form.set_max_content_height(480)
        layout.set_content(form)
        dialog.set_child(layout)
        group = Adw.PreferencesGroup()
        name = Adw.EntryRow(title="Account Name", text=existing["name"] if existing else "")
        group.add(name)
        server = Adw.EntryRow(title="CalDAV URL")
        username = Adw.EntryRow(title="Username")
        password = Adw.PasswordEntryRow(title="Password or App Password")
        for row in (server, username, password):
            group.add(row)
        if existing:
            server.set_text(existing["endpoint"])
            username.set_text(existing["username"])
            for widget in (server, username, name):
                widget.set_sensitive(False)
        content.append(group)
        info = label("Paste the URL, username and app password from your Tasks.org account." if tasks_cloud else
                     "Enter the server’s CalDAV URL and sign-in details.", "dim-label", wrap=True)
        content.append(info)
        status = label("", wrap=True)
        content.append(status)
        submit = Gtk.Button(label="Connect", halign=Gtk.Align.END)
        submit.add_css_class("suggested-action")
        content.append(submit)

        def connect_account(*_args):
            title = name.get_text().strip() or provider_name
            endpoint = server.get_text().strip()
            user = username.get_text().strip()
            credential = password.get_text()
            account_id = existing["id"] if existing else new_id()
            if not endpoint or not user or not credential:
                status.set_label("Enter the server URL, username and password.")
                return
            status.set_label("Checking the connection…")
            submit.set_sensitive(False)
            cancel = threading.Event()
            self.sign_in_cancelled = cancel

            def worker():
                CalDAV(endpoint, user, credential).lists()
                if cancel.is_set():
                    raise SyncError("Sign-in was cancelled.")
                save_secret(account_id, title, credential)
                if not existing:
                    self.store.add_account(account_id, kind, title, endpoint, user)

            def done(_result, error):
                self.sign_in_cancelled = None
                submit.set_sensitive(True)
                status.set_label(error or "Account connected.")
                if not error:
                    dialog.close()
                    for surrounding in dialogs:
                        surrounding.close()
                    self.notify("Account connected. Syncing tasks…")
                    self.schedule_sync(1)

            if not self.run_job(worker, done):
                self.sign_in_cancelled = None
                submit.set_sensitive(True)
                status.set_label("Wait for the current sync to finish and try again.")

        submit.connect("clicked", connect_account)
        dialog.connect("closed", lambda *_: self.sign_in_cancelled.set() if self.sign_in_cancelled else None)
        dialog.present(dialogs[0] if dialogs else self.present())

    def migrate(self, source_id, parent):
        targets = self.store.query("""SELECT lists.id, lists.name, accounts.name AS account FROM lists
            JOIN accounts ON accounts.id=lists.account_id WHERE accounts.kind IN ('caldav','tasksorg')
            ORDER BY account, lists.name""")
        source = self.store.migration_tasks(source_id)
        if not targets or not source:
            dialog = Adw.AlertDialog(heading="Migrate Tasks", body=(
                "Sync your Microsoft account first." if not source else "Connect and sync a Tasks.org or CalDAV account first."))
            dialog.add_response("close", "Close")
            dialog.present(parent)
            return
        subtasks = sum(bool(item["parent_id"]) for item in source)
        counts = f"{len(source) - subtasks} tasks"
        if subtasks:
            counts += f" and {subtasks} {'subtask' if subtasks == 1 else 'subtasks'}"
        dialog = Adw.AlertDialog(heading="Migrate Microsoft To Do Tasks",
            body=f"Copy {counts} from {len({item['list_id'] for item in source})} "
                 "Microsoft lists into one destination list. Cue will verify the copy on the server. "
                 "The originals stay in Microsoft To Do.")
        group = Adw.PreferencesGroup()
        target = Adw.ComboRow(title="Destination List",
                              model=Gtk.StringList.new([f"{item['account']} · {item['name']}" for item in targets]))
        group.add(target)
        group.add(Adw.ActionRow(title="Fields Copied", subtitle="Titles, notes, dates, reminders, priority, completion and subtasks."))
        group.add(Adw.ActionRow(title="Fields Omitted", subtitle="Recurrence, attachments and sharing."))
        dialog.set_extra_child(group)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("copy", "Copy and Verify")
        dialog.set_response_appearance("copy", Adw.ResponseAppearance.SUGGESTED)

        def response(_dialog, clicked):
            if clicked != "copy":
                return
            list_id = targets[target.get_selected()]["id"]

            def worker():
                self.store.queue_migration(source_id, list_id)
                return verify_migration(self.store, list_id, source_id)

            def finished(result, error):
                if not self.window:
                    return
                if error:
                    text = f"Verification could not finish. {error}"
                else:
                    verified, total = result
                    text = f"Verified {verified} of {total} tasks on the destination server."
                report = Adw.AlertDialog(heading="Migration Result", body=text)
                report.add_response("close", "Close")
                report.present(self.window)

            if self.run_job(worker, finished):
                parent.close()
                self.notify("Copying and verifying tasks…")

        dialog.connect("response", response)
        dialog.present(parent)

    def seed_demo(self):
        today = date.today()
        self.store.set_setting("theme", 2)
        personal = self.store.add_list("Personal")
        home = self.store.add_list("Home")
        work = self.store.add_list("Work")
        self.store.add_task(personal, "Return library books", (today - timedelta(days=2)).isoformat())
        train = self.store.add_task(personal, "Book train tickets", today.isoformat())
        self.store.edit_task(train, {"notes": "Check the return fare."})
        self.store.add_task(home, "Water the plants", today.isoformat())
        self.store.add_task(work, "Send project notes", today.isoformat())
        for title in ("Order coffee", "Call the library"):
            task = self.store.add_task(personal, title, today.isoformat())
            self.store.edit_task(task, {"completed": 1})
        for offset, tasks in [(2, ["Feed the sourdough"]), (3, ["Plan the week", "Book the vet", "Buy stamps"]),
                              (5, ["Check travel times", "Pack lunch"])]:
            for title in tasks:
                self.store.add_task(personal, title, (today + timedelta(days=offset)).isoformat())
        self.store.add_task(personal, "Renew travel card", (today + timedelta(days=40)).isoformat())


def desktop_argument(path):
    value = str(path).replace("%", "%%")
    for symbol in ('\\', '"', '`', '$'):
        value = value.replace(symbol, "\\" + symbol)
    return '"' + value + '"'
