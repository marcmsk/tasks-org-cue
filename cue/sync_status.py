from datetime import datetime

from gi.repository import Adw, GLib, Gtk

from .sync import sync_retry_at
from .window import box, label, margins, scrolled, set_spinner_active


class SyncStatusDialog(Adw.Dialog):
    def __init__(self, app):
        super().__init__(title="Sync Status", content_width=540, content_height=425)
        self.app = app
        self.rows = {}
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        content = margins(box(True, 18), 18)
        toolbar.set_content(scrolled(content))

        status = box(True, 8)
        heading = box(spacing=8)
        self.spinner = Gtk.Spinner(valign=Gtk.Align.CENTER)
        heading.append(self.spinner)
        self.heading = label("", "title-2", wrap=True)
        heading.append(self.heading)
        status.append(heading)
        self.description = label("", "dim-label", wrap=True)
        status.append(self.description)
        self.next_sync = label("", "dim-label", wrap=True)
        status.append(self.next_sync)
        self.progress = Gtk.ProgressBar(show_text=True)
        status.append(self.progress)
        content.append(status)
        self.accounts = Adw.PreferencesGroup(title="Accounts")
        content.append(self.accounts)
        self.deletions = Adw.PreferencesGroup(title="Deletions to Review")
        self.delete_rows = []
        self.delete_conflicts = None
        content.append(self.deletions)

        controls = margins(box(spacing=8, halign=Gtk.Align.END), 12)
        log = Gtk.Button(label="Open Sync Log")
        log.connect("clicked", lambda *_: app.open_sync_log())
        controls.append(log)
        self.stop = Gtk.Button(label="Stop Sync")
        self.stop.connect("clicked", lambda *_: app.stop_sync())
        controls.append(self.stop)
        self.start = Gtk.Button(label="Sync Now")
        self.start.add_css_class("suggested-action")
        self.start.connect("clicked", lambda *_: app.sync(manual=True))
        controls.append(self.start)
        toolbar.add_bottom_bar(controls)
        self.set_child(toolbar)
        self.update()

    def update(self):
        app = self.app
        accounts = {account["id"]: account for account in app.store.accounts()}
        active = app.sync_cancelled
        stopping = active is not None and active.is_set()
        self.spinner.set_visible(active is not None)
        set_spinner_active(self.spinner, active is not None)
        self.start.set_sensitive(bool(accounts) and not app.busy)
        self.stop.set_sensitive(not stopping and bool(active or app.retry_source))

        current = app.sync_progress
        show_progress = bool(active and current and current.lists_total)
        self.progress.set_visible(show_progress)
        if show_progress:
            fraction = current.lists_done / current.lists_total
            self.progress.set_fraction(fraction)
            self.progress.set_text(f"{current.lists_done} of {current.lists_total} lists checked · {fraction:.0%}")
        if stopping:
            heading, description = "Stopping Sync", "Finishing the current request…"
        elif active:
            account = accounts.get(current.account_id) if current else None
            heading = f"Syncing {account['name']}" if account else "Syncing Accounts"
            description = (current.message if current else None) or "Checking accounts…"
        elif not accounts:
            heading, description = "No Accounts", "Add an account to sync your tasks."
        else:
            last = app.store.setting("last_sync", {})
            heading = {"complete": "Sync Complete", "failed": "Sync Failed", "waiting": "Waiting to Retry",
                       "stopped": "Sync Stopped", "running": "Sync Interrupted"}.get(last.get("state"), "Ready to Sync")
            description = last.get("message", "Choose Sync Now to check your accounts.")
            if stamp := last.get("at"):
                ended = datetime.fromtimestamp(stamp)
                description += "\nLast attempt on " + ended.strftime("%d %b %Y at %H:%M")
        self.heading.set_text(heading)
        self.description.set_text(description)
        next_sync = app.next_sync_at(accounts.values())
        schedule = "Automatic sync is paused." if app.sync_paused and accounts else ""
        if next_sync is not None:
            schedule = datetime.fromtimestamp(next_sync).strftime("Next sync on %d %b %Y at %H:%M:%S")
        self.next_sync.set_text(schedule)
        self.next_sync.set_visible(bool(schedule))

        for account_id in self.rows.keys() - accounts.keys():
            self.accounts.remove(self.rows.pop(account_id))
        for account_id, account in accounts.items():
            if account_id not in self.rows:
                row = Adw.ActionRow(title=GLib.markup_escape_text(account["name"]))
                self.accounts.add(row)
                self.rows[account_id] = row
            message = app.sync_messages.get(account_id, account["message"])
            if app.sync_paused and sync_retry_at(app.store, account):
                message = "Rate limited. Automatic retry is paused."
            subtitle = "\n".join(part for part in (account["username"], message) if part)
            self.rows[account_id].set_subtitle(GLib.markup_escape_text(subtitle))
        self.accounts.set_visible(bool(accounts))
        self.update_delete_conflicts()

    def update_delete_conflicts(self):
        self.deletions.set_sensitive(not self.app.busy)
        if self.app.busy:
            return
        conflicts = self.app.store.delete_conflicts()
        self.deletions.set_visible(bool(conflicts))
        if conflicts == self.delete_conflicts:
            return
        self.delete_conflicts = conflicts
        for row in self.delete_rows:
            self.deletions.remove(row)
        self.delete_rows.clear()
        for task in conflicts:
            row = Adw.ActionRow(title=GLib.markup_escape_text(task["title"]),
                                subtitle=GLib.markup_escape_text(task["list_name"]))
            review = Gtk.Button(label="Review", valign=Gtk.Align.CENTER)
            review.connect("clicked", lambda _, entry=task: self.review_deletion(entry))
            row.add_suffix(review)
            self.deletions.add(row)
            self.delete_rows.append(row)

    def review_deletion(self, task):
        body = f"“{task['title']}” changed in Microsoft To Do after Cue last downloaded it."
        if not task["delete_conflict_version"]:
            body += "\n\nMicrosoft did not provide a version Cue can use to confirm deletion."
        dialog = Adw.AlertDialog(heading="Review Task Deletion", body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("keep", "Keep Microsoft Copy")
        if task["delete_conflict_version"]:
            dialog.add_response("delete", "Confirm Deletion")
            dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_close_response("cancel")

        def decided(_dialog, response):
            if response == "cancel":
                return
            if self.app.busy:
                self.app.notify("Wait for the current sync to finish and review the deletion again.")
            elif self.app.store.resolve_delete_conflict(task, delete=response == "delete"):
                self.app.task_changed()
            else:
                self.app.notify("The task changed again. Review the latest deletion status.")
            self.update()

        dialog.connect("response", decided)
        dialog.present(self)
