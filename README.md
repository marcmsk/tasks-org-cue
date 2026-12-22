# Cue

Cue is an independent, native GNOME task client. It uses GTK 4 and libadwaita
through PyGObject, SQLite for offline storage, and the desktop keyring for credentials.

## Screenshots

The screenshots use sample tasks and accounts.

### Today in dark mode

![Today in dark mode with the search magnifier at the right of the title, a blue calendar marker, and colored list badges. On-device tasks also show a gray Local badge.](docs/screenshots/cue-today-dark.png)

### Upcoming in light mode

![Upcoming tasks grouped by due date, with colored list badges and a gray Today marker.](docs/screenshots/cue-upcoming-light.png)

### Selected-list timeline in dark mode

![The Personal list arranged on a subtle timeline with Overdue, Due Today, This week, This month, Later, and Completed sections. This month is collapsed while Later remains expanded.](docs/screenshots/cue-list-timeline-dark.png)

### Live search and task details

![The Home list filtered by “water,” with a clear button in the search field and the autosaving Task Details panel open. Subtasks have drag handles.](docs/screenshots/cue-task-details-dark.png)

### Delete List confirmation

![The Delete List dialog asks for the exact list name before enabling Delete.](docs/screenshots/cue-delete-list-light.png)

### Unscheduled tasks and preferences

![The Unscheduled sidebar view with tasks from multiple lists. A crossed-out calendar appears before each task's badges.](docs/screenshots/cue-unscheduled-light.png)

![Preferences in dark mode with controls for undated-task sorting, week and month groups, optional sidebar views, and due-date notifications.](docs/screenshots/cue-preferences-dark.png)

### Custom Repeat

![The Custom Repeat dialog with a two-week interval and Wednesday and Sunday selected.](docs/screenshots/cue-custom-repeat-light.png)

### Sync status

![A sync warning in the header and the Sync Status dialog showing a sample Microsoft To Do deletion to review and the Open Sync Log button.](docs/screenshots/cue-sync-status-dark.png)

## Run on GNOME

On Fedora, the runtime packages are `gtk4`, `libadwaita`, `python3-gobject`,
`python3-cairo`, `python3-dateutil` and `libsecret`. Cue uses GTK 4.16 or newer and libadwaita 1.5 or
newer.

```sh
make demo   # Sample tasks in a temporary library
make run    # Your own task library
make check  # Local tests and desktop entry validation
```

Install the launcher, icon and D-Bus service to try notifications and dock badges
in a GNOME login session. To install for your user, run
`make install PREFIX="$HOME/.local"` with `~/.local/bin` on your session's PATH.
The installed app is available as **Cue** from the app grid.
The installer refreshes the running session's D-Bus service list when available.
After an update, choose **Menu → Quit Cue** and reopen the app to load the
installed version. Closing the window can leave Cue running in the background.

Under **Preferences**, choose Follow System, Light or Dark. Enable **Keep
Running After Closing the Window** to leave reminders and sync active when you
press X. **Start at Login** is optional. **Quit Cue** stops processing for the
current session. Notifications open their task and support completing or snoozing
it for ten minutes. Reminders that become due while the session is suspended
are checked when it resumes.

Under **Preferences → Notifications**, enable **Notify on the Due Date**
to notify at a chosen local time for tasks without an explicit reminder.
Cue checks for these notifications on the task's due date.

In Task Details, pick a reminder date and use the clock button to choose the
hour and minute, or type the time directly. Task Details saves edits
automatically and briefly highlights each saved field. Use **Add a subtask…**
to create a subtask. You can check it off, open it to edit it, or drag its handle
to reorder it under the same parent.
Local and CalDAV tasks support nested subtasks. Microsoft To Do syncs subtasks
as single-level checklist items with a title and completion state.

Use **Repeat** below the due date to set daily, weekday, weekly, monthly, or
yearly repeats. **Custom…** lets you set the interval and choose days for a
weekly repeat. The repeat icon marks the series in task lists. Local and
CalDAV tasks advance to the next date when completed. Microsoft To Do advances
its series when the completion syncs.

Pin Cue in Dash to Dock and enable notification counters under **Show Icons
Emblems** to see a badge for uncleared GNOME notifications.

## Accounts and migration

- **Tasks.org Cloud** uses the CalDAV URL, username and app password shown when
  you [create an app password](https://tasks.org/docs/app_passwords/).
- **CalDAV** requires a server that exposes a VTODO task list. Use its HTTPS
  CalDAV URL and account or app password. HTTP is accepted only for loopback
  development servers.
- **Microsoft To Do** can sign in through GNOME Online Accounts. Select
  **Add Account → Microsoft To Do**, then use an existing Microsoft 365
  account or follow GNOME's sign-in prompt in your browser. Keep **Calendars**
  enabled for that account in **Settings → Online Accounts** so Cue can use its
  task access. Cue loads the account's lists, tasks, and assigned categories.
  Work or school accounts can be subject to their organization's consent policy.
  GNOME manages the credentials for this connection.

**Menu → Sync Status…** shows live list progress, the last result, and when
Cue will sync next. **Stop Sync** lets the current request finish and pauses
automatic sync until you choose **Sync Now** or restart Cue.
Click the header spinner or warning icon to open Sync Status. Turn both
indicators on or off under **Preferences → Appearance → Show Sync Indicator**.

Use an account's **Remove from Cue**
button to disconnect it locally. Choose **Keep Local Copy** to keep its
downloaded tasks and unsynced changes under **On This Device**.
If Microsoft rate-limits a sync, Accounts shows the retry time. Cue keeps
downloaded tasks and retries while the app is running.

Right-click a sidebar list or use its gear menu to change its color. Combined
views show each task's list name and color. On-device tasks also show a **Local**
badge. The calendar's Today marker picks up the color of the selected list.
Use the eye button to hide a list from the sidebar and combined views.
**Menu → Show Hidden Lists**
reveals hidden lists so you can open or restore them individually.
Hover over or select the search icon beside the view title to filter tasks by
title or notes. The field stays visible while a filter is active, and the icon
becomes a clear button. The field folds away when you leave it empty. Choose
**All Tasks** to search across lists. Press **Ctrl+F** to focus the field or
**Esc** in the field to clear it.

Tasks without a due date show a crossed-out calendar. Under
**Preferences → Task Views**, choose where undated tasks sort and whether to
show week and month groups or the **Reminders**, **Overdue**, and **Unscheduled**
sidebar views.

Star a list to move it to **Favorites**. Hover over an account heading to
reveal its sign-in name, the **+** button, and the arrow for collapsing its
lists.

Use the arrow on **Completed** to hide or show completed tasks. Cue remembers
whether the section is collapsed.
Selected lists arrange dated tasks on a subtle timeline with **Due Today**,
**This week**, **This month**, and **Later** sections. The latter two sections
can be collapsed, and Cue remembers their state. Turn off **Show List Timeline**
under **Preferences → Appearance** to use the standard unindented group layout.
Tasks without a due date appear at the top or bottom of **Later**, according to
the **Show Unscheduled Tasks First** preference.
Turn off **Show Week and Month Groups** to combine every remaining open task
under **Later**.

When Cue reopens, it restores the last selected list or view.

### Optional direct Microsoft sign-in for distributors

To ship browser sign-in under Cue's own name, register the build once with
[Microsoft Entra](https://learn.microsoft.com/en-us/entra/identity-platform/quickstart-register-app).
Use the **Mobile and desktop applications** platform, the redirect URI
`http://localhost`, and the delegated Microsoft Graph permission
`Tasks.ReadWrite`. Choose the registration option for accounts in any
organization and personal Microsoft accounts.

Set `CUE_MICROSOFT_CLIENT_ID` to Cue's public Application (Client) ID when running
`make install`. The installed app remembers it across updates. You can also
set the environment variable when running from source. The app uses PKCE and
needs no client secret.

### Migrate from Microsoft To Do

For migration, sync both accounts, then choose **Accounts → Migrate…** on the
Microsoft account. Select an existing Tasks.org or CalDAV destination list.
Cue previews the mapping, copies the tasks and reads them back from the
destination. Repeating the same migration skips previous copies in that list.
The Microsoft originals remain available in the source account.

Cue migrates titles, notes, due dates, reminders, priority, completion and
subtasks into one selected list. Attachments, recurrence and sharing are outside
this migration.
CalDAV sync preserves untouched iCalendar metadata, and Cue leaves conflicting
local edits pending for review. The sync and migration tests use fixtures. Live
provider interoperability and GNOME Shell notification delivery need real
accounts and an installed desktop session to verify.

## Changelog

### Unreleased

- Task search opens beside the view title from a fixed magnifier. The field
  stays visible while filtering, and the same icon becomes a clear button.
- **Delete List…** opens from List Settings or the right-click menu. Enter the
  exact list name to confirm. The list and its tasks disappear immediately,
  then return with an alert if deletion fails.
- Task Details now autosaves edits and briefly highlights the saved field.
  Drag subtask handles to change their order, and select Today directly when
  filling a blank date. Change a task's category between on-device lists
  and one cloud account; direct moves between cloud accounts remain part of
  the migration workflow.
- Sidebar list and category rows show open-task counts for today and overdue
  tasks. The Today view shows both counts, while Overdue shows its own count.
- The optional **Unscheduled** sidebar view collects tasks without due dates.
  Preferences control whether undated tasks sort first or last, and a
  crossed-out calendar marks them in task rows.
- Selected lists arrange tasks on a subtle date-group timeline that can be
  disabled from Appearance preferences. Optional **This week** and **This
  month** sections can be collapsed or combined into **Later** from Task Views
  preferences.
- Combined views show colored list badges and a separate **Local** badge for
  on-device tasks. The calendar's Today marker follows the selected list's
  color, with a contrasting workload line. Sidebar headings and hover controls
  are smaller.
- Opt in to due-date notifications at a configurable local time for tasks
  without an explicit reminder.
- The clickable header sync indicator opens **Sync Status** and shows a warning
  when sync needs attention. Cue keeps a rotating sync log, with optional debug
  logging in **Preferences → Sync Diagnostics**.
- Sync spinners remain animated across live progress updates. Cue also repairs
  private file permissions for its local task database and sync logs at startup.
- Microsoft To Do date edits can sync across unrelated server changes.
  **Sync Status** lets you review deletions blocked by a changed server copy.
  Cue preserves an explicit **Medium** priority on this device when Microsoft
  reports normal importance.

## Credits

The launcher is adapted from [Tasks.org artwork](https://github.com/tasks/tasks/blob/main/graphics/icon.svg),
distributed by that project under the [GNU GPL v3](https://github.com/tasks/tasks/blob/main/LICENSE).
