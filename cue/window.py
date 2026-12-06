import calendar
import json
from collections import Counter, defaultdict
from datetime import date, datetime, timezone

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from .recurrence import REPEAT_CHOICES, repeat_preset


def box(vertical=False, spacing=0, **kwargs):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,
                   spacing=spacing, **kwargs)


def margins(widget, value):
    widget.set_margin_start(value)
    widget.set_margin_end(value)
    widget.set_margin_top(value)
    widget.set_margin_bottom(value)
    return widget


def label(text="", *classes, **kwargs):
    item = Gtk.Label(label=text, xalign=0, **kwargs)
    for css in classes:
        item.add_css_class(css)
    return item


def icon_button(icon, description, fn=None):
    button = Gtk.Button(icon_name=icon, tooltip_text=description)
    button.add_css_class("flat")
    if fn:
        button.connect("clicked", fn)
    return button


def scrolled(child):
    return Gtk.ScrolledWindow(child=child, hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)


def empty(container):
    child = container.get_first_child()
    while child:
        next_child = child.get_next_sibling()
        container.remove(child)
        child = next_child


def short_date(value):
    day = date.fromisoformat(value)
    return "Today" if day == date.today() else day.strftime("%a %d %b")


def local_time(stamp):
    return datetime.fromisoformat(stamp).astimezone()


CSS = """
.cue-sidebar { background: var(--sidebar-bg-color); }
.cue-detail { background: var(--secondary-sidebar-bg-color); }
.cue-dark .cue-sidebar { background: #262628; }
.cue-dark .cue-detail { background: #252527; }
.cue-dark .cue-content { background: #1d1d1f; }
.cue-calendar-day { padding: 0; min-width: 32px; min-height: 34px; border-radius: 8px; font-weight: normal; }
.cue-calendar-day .cue-numeral { font-variant-numeric: tabular-nums; }
.cue-calendar-day.cue-selected { background: var(--accent-bg-color); color: var(--accent-fg-color); }
.cue-calendar-day.cue-today.cue-selected { background: transparent; }
.cue-calendar-day.cue-today.cue-selected .cue-numeral {
    background: var(--accent-bg-color); min-width: 32px; min-height: 32px; border-radius: 16px;
}
.cue-calendar-day.cue-past:not(.cue-selected):not(:hover):not(:focus-visible) .cue-numeral { opacity: .40; }
.cue-calendar-day.cue-empty:not(.cue-selected):not(:hover):not(:focus-visible) .cue-numeral { opacity: .65; }
.cue-sidebar-row { padding: 0 8px; min-height: 34px; font-weight: normal; }
.cue-sidebar-list { border-radius: 8px; }
.cue-sidebar-row.cue-scope-selected, .cue-sidebar-list.cue-scope-selected {
    background: color-mix(in srgb, var(--accent-bg-color) 38%, transparent);
}
.cue-sidebar-list.cue-scope-selected > button.cue-sidebar-row { background: transparent; }
button.cue-sidebar-control, menubutton.cue-sidebar-control > button { opacity: 0; }
.cue-sidebar-control, .cue-sidebar-control > button { min-width: 24px; min-height: 26px; padding: 0 3px; }
.cue-sidebar-hover button.cue-sidebar-control, .cue-sidebar-hover menubutton.cue-sidebar-control > button,
button.cue-sidebar-control:focus-visible, menubutton.cue-sidebar-control > button:focus-visible,
.cue-hidden-list .cue-list-visibility { opacity: 1; }
.cue-c0 { --cue-list-color: #62a0ea; } .cue-c1 { --cue-list-color: #8ff0a4; }
.cue-c2 { --cue-list-color: #c061cb; } .cue-c3 { --cue-list-color: #ffbe6f; }
.cue-c4 { --cue-list-color: #99c1f1; } .cue-c5 { --cue-list-color: #e66c70; }
.cue-c6 { --cue-list-color: #38adad; } .cue-c7 { --cue-list-color: #949390; }
.cue-list-dot {
    background-color: var(--cue-list-color, #62a0ea);
    min-width: 10px; min-height: 10px; margin: 0 3px; border-radius: 5px;
}
.cue-list-badge {
    background-color: color-mix(in srgb, var(--cue-list-color, #62a0ea) 24%, transparent);
    border-radius: 6px; padding: 2px 6px;
}
.cue-list-badge .cue-list-dot { min-width: 6px; min-height: 6px; margin: 0; border-radius: 3px; }
.cue-priority { border-radius: 6px; padding: 2px 6px; background: color-mix(in srgb, currentColor 14%, transparent); }
.cue-priority-high { color: var(--error-color, #c01c28); }
.cue-priority-medium { color: var(--warning-color, #955a08); }
.cue-priority-low { color: var(--accent-color, #1a5fb4); }
.cue-task-row { padding: 8px; }
.cue-task-row.cue-task-selected { background: color-mix(in srgb, var(--accent-bg-color) 33%, transparent); }
"""


class MiniCalendar(Gtk.Box):
    def __init__(self, changed):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.month = date.today().replace(day=1)
        self.selection = date.today()
        self.changed = changed
        self.tasks = []
        toolbar = box(spacing=4)
        toolbar.append(icon_button("go-previous-symbolic", "Previous month", lambda *_: self.change_month(-1)))
        self.heading = label("", "heading", hexpand=True)
        self.heading.set_xalign(0.5)
        toolbar.append(self.heading)
        toolbar.append(icon_button("go-next-symbolic", "Next month", lambda *_: self.change_month(1)))
        self.append(toolbar)
        self.grid = Gtk.Grid(column_homogeneous=True, row_spacing=2, hexpand=True)
        self.append(self.grid)

    def change_month(self, delta):
        position = self.month.year * 12 + self.month.month - 1 + delta
        year, month = divmod(position, 12)
        if 1 <= year <= 9999:
            self.month = date(year, month + 1, 1)
            self.render()

    def select(self, day):
        self.selection = day
        if day:
            self.month = day.replace(day=1)
        self.render()

    def render(self):
        empty(self.grid)
        today = date.today()
        due = Counter(task["due"] for task in self.tasks if task["due"])
        completed = Counter(task["due"] for task in self.tasks if task["due"] and task["completed"])
        self.heading.set_label(self.month.strftime("%B %Y"))
        for column, name in enumerate(calendar.day_abbr):
            weekday = label(name[0], "caption", "dim-label")
            weekday.set_xalign(0.5)
            self.grid.attach(weekday, column, 0, 1, 1)
        first, length = calendar.monthrange(self.month.year, self.month.month)
        for n in range(1, length + 1):
            day = self.month.replace(day=n)
            stamp = day.isoformat()
            done = completed[stamp]
            remaining = due[stamp] - done
            tip = (f"Today · {done} of {due[stamp]} completed" if day == today else
                   f"{day.strftime('%A %d %B')} · {remaining} open {'task' if remaining == 1 else 'tasks'}")
            button = Gtk.Button(tooltip_text=tip)
            button.update_property([Gtk.AccessibleProperty.LABEL], [tip])
            button.add_css_class("flat")
            button.add_css_class("cue-calendar-day")
            if day == self.selection:
                button.add_css_class("cue-selected")
            if day == today:
                button.add_css_class("cue-today")
            elif day < today:
                button.add_css_class("cue-past")
            elif not remaining:
                button.add_css_class("cue-empty")
            numeral = label(str(n), "cue-numeral")
            numeral.set_xalign(0.5)
            numeral.set_valign(Gtk.Align.CENTER)
            if day == today:
                numeral.set_halign(Gtk.Align.CENTER)
            if day > today and remaining:
                overlay = Gtk.Overlay(child=numeral)
                marks = Gtk.DrawingArea(can_target=False)
                marks.set_draw_func(self.draw_workload, remaining)
                overlay.add_overlay(marks)
                button.set_child(overlay)
            else:
                button.set_child(numeral)
            button.connect("clicked", lambda _button, selected=day: self.changed(selected))
            position = first + n - 1
            self.grid.attach(button, position % 7, position // 7 + 1, 1, 1)

    @staticmethod
    def draw_workload(widget, ctx, width, height, remaining):
        x, y = width / 2, height / 2
        color = widget.get_color()
        ctx.set_line_cap(1)
        ctx.set_source_rgba(color.red, color.green, color.blue, 0.38)
        ctx.set_line_width(1.45)
        half = min(10, remaining * 2)
        ctx.move_to(x - half, y + 10)
        ctx.line_to(x + half, y + 10)
        ctx.stroke()


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Cue", default_width=1150, default_height=760)
        self.set_size_request(375, 420)
        self.app = app
        self.store = app.store
        self.scope = "today"
        self.day = date.today()
        self.task_id = None
        self.cache = []
        self.tasks_by_id = {}
        self.children = {}
        self.categories = {}
        self.subtask_rows = None
        self.day_stamp = date.today()
        self.connect("close-request", self.close_window)

        self.root = Adw.ToastOverlay()
        self.set_content(self.root)
        view = Adw.ToolbarView()
        self.root.set_child(view)
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title="Cue"))
        view.add_top_bar(header)
        self.sidebar_toggle = icon_button("sidebar-show-symbolic", "Toggle sidebar", self.toggle_sidebar)
        header.pack_start(self.sidebar_toggle)
        self.search_toggle = Gtk.ToggleButton(icon_name="system-search-symbolic", tooltip_text="Search")
        self.search_toggle.add_css_class("flat")
        header.pack_end(self.search_toggle)
        menu = Gtk.MenuButton(icon_name="open-menu-symbolic", tooltip_text="Menu",
                              menu_model=app.main_menu())
        menu.add_css_class("flat")
        header.pack_end(menu)

        self.left = Adw.OverlaySplitView(min_sidebar_width=245, max_sidebar_width=290,
                                         sidebar_width_fraction=0.25, enable_show_gesture=True)
        view.set_content(self.left)
        self.right = Adw.OverlaySplitView(sidebar_position=Gtk.PackType.END,
                                          min_sidebar_width=315, max_sidebar_width=360,
                                          sidebar_width_fraction=0.32, show_sidebar=False)
        self.left.set_content(self.right)
        for width, split in [(685, self.left), (1020, self.right)]:
            breakpoint = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(f"max-width: {width}sp"))
            breakpoint.add_setter(split, "collapsed", True)
            self.add_breakpoint(breakpoint)
        self.left.connect("notify::collapsed", self.sidebar_size_changed)

        side = margins(box(True, 12), 10)
        side.add_css_class("cue-sidebar")
        side_scroller = scrolled(side)
        side_scroller.add_css_class("cue-sidebar")
        self.left.set_sidebar(side_scroller)
        self.calendar = MiniCalendar(self.select_day)
        side.append(self.calendar)
        self.navigation = box(True, 2)
        side.append(self.navigation)

        main = box(True)
        main.add_css_class("cue-content")
        self.right.set_content(main)
        self.search_bar = Gtk.SearchBar()
        self.search = Gtk.SearchEntry(placeholder_text="Search tasks")
        self.search.connect("search-changed", lambda *_: self.render_tasks())
        self.search_bar.set_child(self.search)
        self.search_bar.connect_entry(self.search)
        main.append(self.search_bar)
        self.search_toggle.bind_property("active", self.search_bar, "search-mode-enabled",
                                         flags=GObject.BindingFlags.BIDIRECTIONAL)
        self.search_bar.connect("notify::search-mode-enabled", lambda *_: self.render_tasks())
        self.search_bar.set_key_capture_widget(self)
        page = Adw.Clamp(maximum_size=860, tightening_threshold=520)
        self.content = margins(box(True, 12), 20)
        self.title = label("Today", "title-1")
        self.content.append(self.title)
        self.task_groups = box(True, 14)
        self.content.append(self.task_groups)
        page.set_child(self.content)
        main.append(scrolled(page))
        quick = margins(box(spacing=6), 12)
        self.quick = Gtk.Entry(hexpand=True, placeholder_text="Add a task…")
        self.quick.connect("activate", self.quick_add)
        quick.append(self.quick)
        add = icon_button("list-add-symbolic", "Add task", self.quick_add)
        add.add_css_class("suggested-action")
        quick.append(add)
        main.append(quick)
        self.quick_bar = quick

        detail = box(True, 4)
        detail.add_css_class("cue-detail")
        self.right.set_sidebar(detail)
        details_header = margins(box(spacing=8), 10)
        details_header.append(label("Task Details", "heading", hexpand=True))
        details_header.append(icon_button("window-close-symbolic", "Close details", self.close_details))
        detail.append(details_header)
        self.editor = margins(box(True, 14), 12)
        detail.append(scrolled(self.editor))
        self.theme_changed(Adw.StyleManager.get_default())
        self.refresh()

    def theme_changed(self, manager):
        if manager.get_dark():
            self.add_css_class("cue-dark")
        else:
            self.remove_css_class("cue-dark")
        self.calendar.queue_draw()

    def sidebar_size_changed(self, split, _prop):
        split.set_show_sidebar(not split.get_collapsed())

    def toggle_sidebar(self, *_):
        self.left.set_show_sidebar(not self.left.get_show_sidebar())

    def toast(self, message):
        self.root.add_toast(Adw.Toast(title=message))

    def close_window(self, *_):
        self.app.closing_window(self)
        return False

    def select_day(self, day):
        self.day = day
        self.scope = "today" if day == date.today() else "date"
        self.refresh()
        if self.left.get_collapsed():
            self.left.set_show_sidebar(False)

    def select_scope(self, key):
        self.scope = key
        self.day = date.today() if key == "today" else None
        self.refresh()
        if self.left.get_collapsed():
            self.left.set_show_sidebar(False)

    def refresh(self):
        self.lists = self.store.lists()
        self.lists_by_id = {item["id"]: item for item in self.lists}
        self.hidden_lists = {item["id"] for item in self.lists if item["hidden"]}
        self.show_hidden = self.app.lookup_action("show-hidden-lists").get_state().get_boolean()
        self.cache = self.store.tasks()
        self.tasks_by_id = {task["id"]: task for task in self.cache}
        self.visible_tasks = []
        self.children = defaultdict(list)
        self.categories = defaultdict(lambda: defaultdict(set))
        for task in self.cache:
            if task["parent_id"]:
                self.children[task["parent_id"]].append(task)
            if task["list_id"] in self.hidden_lists:
                continue
            self.visible_tasks.append(task)
            if task["account_kind"] != "microsoft" or not task["raw"]:
                continue
            try:
                metadata = json.loads(task["raw"])
            except json.JSONDecodeError:
                continue
            if not isinstance(metadata, dict) or not isinstance(tags := metadata.get("categories"), list):
                continue
            for tag in tags:
                if isinstance(tag, str) and tag.strip():
                    self.categories[task["account_id"]][tag].add(task["id"])
        list_selected = self.scope in self.lists_by_id and (self.show_hidden or self.scope not in self.hidden_lists)
        tag_selected = isinstance(self.scope, tuple) and self.scope[1] in self.categories.get(self.scope[0], {})
        if not (list_selected or tag_selected or self.scope in ("today", "upcoming", "all", "date", "reminders")):
            self.scope = "today"
            self.day = date.today()
        if self.task_id and self.task_id not in self.tasks_by_id:
            self.right.set_show_sidebar(False)
            self.task_id = None
            self.subtask_rows = None
        self.day_stamp = date.today()
        self.calendar.tasks = self.visible_tasks
        self.calendar.select(self.day)
        self.render_sidebar()
        self.render_tasks()
        self.render_subtasks()

    def sidebar_row(self, text, key, icon=None, item=None):
        button = Gtk.Button(hexpand=True)
        button.add_css_class("flat")
        button.add_css_class("cue-sidebar-row")
        row = box(spacing=8)
        if icon:
            row.append(Gtk.Image(icon_name=icon))
        elif item is not None:
            dot = Gtk.Box(valign=Gtk.Align.CENTER)
            dot.add_css_class("cue-list-dot")
            dot.add_css_class(f"cue-c{item['color']}")
            row.append(dot)
        row.append(label(text, hexpand=True, ellipsize=Pango.EllipsizeMode.END))
        button.set_child(row)
        button.connect("clicked", lambda *_: self.select_scope(key))
        widget = button if item is None else self.list_sidebar_row(button, item)
        if self.scope == key:
            widget.add_css_class("cue-scope-selected")
        self.navigation.append(widget)

    def reveal_sidebar_controls(self, widget):
        motion = Gtk.EventControllerMotion()
        motion.connect("enter", lambda *_: widget.add_css_class("cue-sidebar-hover"))
        motion.connect("leave", lambda *_: widget.remove_css_class("cue-sidebar-hover"))
        widget.add_controller(motion)

    def list_sidebar_row(self, button, item):
        row = box()
        row.add_css_class("cue-sidebar-list")
        row.append(button)
        self.reveal_sidebar_controls(row)
        hidden = bool(item["hidden"])
        if hidden:
            row.add_css_class("cue-hidden-list")
        action_target = GLib.Variant("s", item["id"])
        visibility_label = "Unhide List" if hidden else "Hide List"
        menu = Gio.Menu()
        for title, action in (("List Color…", "app.list-color"), (visibility_label, "app.toggle-list-hidden")):
            entry = Gio.MenuItem.new(title, None)
            entry.set_action_and_target_value(action, action_target)
            menu.append_item(entry)
        gear = Gtk.MenuButton(icon_name="emblem-system-symbolic", tooltip_text="List Settings", menu_model=menu,
                              has_frame=False, valign=Gtk.Align.CENTER)
        gear.add_css_class("cue-sidebar-control")
        row.append(gear)
        visibility = icon_button("view-conceal-symbolic" if hidden else "view-reveal-symbolic", visibility_label)
        visibility.set_action_target_value(action_target)
        visibility.set_action_name("app.toggle-list-hidden")
        visibility.set_valign(Gtk.Align.CENTER)
        visibility.add_css_class("cue-sidebar-control")
        visibility.add_css_class("cue-list-visibility")
        row.append(visibility)
        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        click.connect("pressed", lambda *_: gear.popup())
        button.add_controller(click)
        return row

    def sidebar_group(self, title, lists, account=None):
        heading = box(spacing=4)
        heading.set_margin_top(12)
        heading.set_margin_start(8)
        heading.append(label(title, "heading", "dim-label", hexpand=True, ellipsize=Pango.EllipsizeMode.END))
        add = icon_button("list-add-symbolic", f"Add List to {title}", lambda *_: self.app.new_list(account))
        add.add_css_class("cue-sidebar-control")
        heading.append(add)
        self.reveal_sidebar_controls(heading)
        self.navigation.append(heading)
        for item in lists:
            if self.show_hidden or item["id"] not in self.hidden_lists:
                self.sidebar_row(item["name"], item["id"], item=item)

    def render_sidebar(self):
        empty(self.navigation)
        for text, key, icon in [("Today", "today", "x-office-calendar-symbolic"),
                                ("Upcoming", "upcoming", "go-next-symbolic"),
                                ("All Tasks", "all", "view-list-symbolic")]:
            self.sidebar_row(text, key, icon)
        reminders_visible = any(item["list_id"] not in self.hidden_lists for item in self.store.active_reminders())
        if self.scope == "reminders" or reminders_visible:
            self.sidebar_row("Reminders", "reminders", "alarm-symbolic")
        self.sidebar_group("On This Device", [item for item in self.lists if not item["account_id"]])
        for account in self.store.accounts():
            account_id = account["id"]
            self.sidebar_group(account["name"], [item for item in self.lists if item["account_id"] == account_id], account)
            if tags := self.categories.get(account_id):
                heading = label("Categories", "caption", "dim-label")
                heading.set_margin_start(10)
                self.navigation.append(heading)
                for tag in sorted(tags, key=str.casefold):
                    self.sidebar_row(tag, (account_id, tag), "bookmark-new-symbolic")
        add_account = icon_button("list-add-symbolic", "Add Account", lambda *_: self.app.add_account())
        add_account.set_halign(Gtk.Align.START)
        self.navigation.append(add_account)

    def render_tasks(self):
        empty(self.task_groups)
        self.quick_bar.set_visible(not isinstance(self.scope, tuple))
        today = date.today().isoformat()
        needle = self.search.get_text().strip().casefold() if self.search_bar.get_search_mode() else ""
        current_list = self.lists_by_id.get(self.scope)
        tasks = self.cache if current_list and current_list["hidden"] and not needle else self.visible_tasks
        show_list_badge = not needle and self.scope in ("today", "upcoming")
        if needle:
            name, groups = "Search Results", [("", [t for t in tasks if needle in (t["title"] + " " + t["notes"]).casefold()])]
        elif self.scope == "today":
            name, groups = "Today", [
                ("Overdue", [t for t in tasks if t["due"] and t["due"] < today and not t["completed"]]),
                ("Due Today", [t for t in tasks if t["due"] == today and not t["completed"]]),
                ("Completed", [t for t in tasks if t["due"] == today and t["completed"]]),
            ]
        elif self.scope == "upcoming":
            name, groups = "Upcoming", []
            index = {}
            for task in tasks:
                if not task["completed"] and task["due"] and task["due"] > today:
                    index.setdefault(task["due"], []).append(task)
            groups = [(short_date(due), items) for due, items in index.items()]
        elif self.scope == "date":
            name = self.day.strftime("%A, %d %B")
            groups = [("", [t for t in tasks if t["due"] == self.day.isoformat()])]
        elif self.scope == "reminders":
            active = {item["id"] for item in self.store.active_reminders()}
            name, groups = "Reminders", [("", [t for t in tasks if t["id"] in active])]
        elif isinstance(self.scope, tuple):
            account_id, name = self.scope
            tagged = self.categories.get(account_id, {}).get(name, set())
            groups = [("", [task for task in tasks if task["id"] in tagged])]
        else:
            name = current_list["name"] if current_list else "All Tasks"
            current = [t for t in tasks if not t["parent_id"] and
                       (self.scope == "all" or t["list_id"] == self.scope)]
            groups = [("", [t for t in current if not t["completed"]]),
                      ("Completed", [t for t in current if t["completed"]])]
        self.title.set_label(name)
        for heading, items in groups:
            if not items:
                continue
            if heading:
                self.task_groups.append(label(heading, "heading"))
            rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            rows.add_css_class("boxed-list")
            rows.connect("row-activated", lambda _, row: self.open_task(row.task_id))
            self.task_groups.append(rows)
            for task in items:
                row = self.task_row(task, show_list_badge=show_list_badge)
                rows.append(row)
                if task["id"] == self.task_id and self.right.get_show_sidebar():
                    row.add_css_class("cue-task-selected")
        if not any(items for _, items in groups):
            syncing = self.app.sync_messages.get(current_list["account_id"]) if current_list and not needle else None
            if syncing:
                page = Adw.StatusPage(icon_name="view-refresh-symbolic", title="Syncing tasks…", description=syncing)
            else:
                page = Adw.StatusPage(icon_name="object-select-symbolic",
                                      title="No matching tasks" if needle else "No tasks",
                                      description="" if needle else "Use the field below to add a task.")
            page.add_css_class("compact")
            self.task_groups.append(page)

    def task_row(self, task, *, nested=False, show_list_badge=False):
        row = Gtk.ListBoxRow()
        row.task_id = task["id"]
        row.add_css_class("cue-task-row")
        line = box(spacing=8)
        title_text = " ".join(task["title"].split()) or "Untitled task"
        checkbox = Gtk.CheckButton(active=bool(task["completed"]), valign=Gtk.Align.CENTER)
        checkbox.update_property([Gtk.AccessibleProperty.LABEL], [f"Complete {title_text}"])
        checkbox.connect("toggled", lambda widget: self.update_completion(task["id"], widget.get_active()))
        line.append(checkbox)
        words = box(True, 2, hexpand=True, valign=Gtk.Align.CENTER)
        title = label(title_text, single_line_mode=True, ellipsize=Pango.EllipsizeMode.END)
        if task["completed"]:
            title.add_css_class("dim-label")
            attrs = Pango.AttrList()
            attrs.insert(Pango.attr_strikethrough_new(True))
            title.set_attributes(attrs)
        words.append(title)
        parts = []
        if not nested:
            if not show_list_badge and task["list_id"] != self.scope:
                parts.append(task["list_name"])
            if parent := self.tasks_by_id.get(task["parent_id"]):
                parts.append(" ".join(parent["title"].split()))
        children = self.children.get(task["id"])
        if children:
            checked = sum(child["completed"] for child in children)
            parts.append(f"{checked}/{len(children)} subtasks")
        if task["due"]:
            parts.append(short_date(task["due"]))
        if task["reminder"]:
            parts.append(local_time(task["reminder"]).strftime("%H:%M"))
        if parts:
            words.append(label(" · ".join(parts), "caption", "dim-label", single_line_mode=True,
                               ellipsize=Pango.EllipsizeMode.END))
        line.append(words)
        if task["sync_error"]:
            line.append(Gtk.Image(icon_name="dialog-warning-symbolic", tooltip_text=task["sync_error"]))
        if task["recurrence"]:
            line.append(Gtk.Image(icon_name="media-playlist-repeat-symbolic", tooltip_text="Recurring task"))
        if priority := task["priority"]:
            tone = "high" if priority < 5 else "low" if priority > 5 else "medium"
            line.append(label(tone.title(), "caption", "cue-priority", f"cue-priority-{tone}",
                              valign=Gtk.Align.CENTER, tooltip_text=f"{tone.title()} priority"))
        if show_list_badge:
            badge = box(spacing=5, valign=Gtk.Align.CENTER, tooltip_text=task["list_name"])
            badge.add_css_class("cue-list-badge")
            badge.add_css_class(f"cue-c{task['list_color']}")
            dot = Gtk.Box(valign=Gtk.Align.CENTER)
            dot.add_css_class("cue-list-dot")
            badge.append(dot)
            badge.append(label(task["list_name"], "caption", single_line_mode=True,
                               max_width_chars=16, ellipsize=Pango.EllipsizeMode.END))
            line.append(badge)
        line.append(Gtk.Image(icon_name="go-next-symbolic"))
        row.set_child(line)
        return row

    def update_completion(self, task_id, completed):
        self.app.change_task(task_id, {"completed": int(completed)})

    def quick_add(self, *_):
        title = self.quick.get_text().strip()
        if not title:
            self.quick.grab_focus()
            return
        destination = self.scope if self.scope in self.lists_by_id else next(
            (item["id"] for item in self.lists if not item["account_id"] and not item["hidden"]), None)
        if destination is None:
            self.toast("Open a list to add a task")
            return
        due = self.day.isoformat() if self.scope in ("today", "date") else None
        self.store.add_task(destination, title, due)
        self.quick.set_text("")
        self.app.task_changed()

    def open_task(self, task_id):
        task = self.store.task(task_id)
        if not task:
            self.toast("This task is no longer available")
            return
        self.task_id = task_id
        self.build_editor(task)
        self.right.set_show_sidebar(True)
        self.render_tasks()

    def close_details(self, *_):
        self.right.set_show_sidebar(False)
        self.task_id = None
        self.subtask_rows = None
        self.render_tasks()

    def render_subtasks(self):
        if self.subtask_rows is None:
            return
        empty(self.subtask_rows)
        children = self.children.get(self.task_id, ())
        self.subtask_rows.set_visible(bool(children))
        for child in children:
            self.subtask_rows.append(self.task_row(child, nested=True))

    def subtask_section(self, task_id):
        group = box(True, 8)
        group.append(label("Subtasks", "heading"))
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        rows.add_css_class("boxed-list")
        rows.connect("row-activated", lambda _, row: self.open_task(row.task_id))
        group.append(rows)
        self.subtask_rows = rows
        self.render_subtasks()

        add = box(spacing=4)
        entry = Gtk.Entry(placeholder_text="Add a subtask…", hexpand=True, width_chars=12)
        add.append(entry)

        def create(*_args):
            name = entry.get_text().strip()
            if not name:
                entry.grab_focus()
                return
            if not self.store.add_subtask(task_id, name):
                self.toast("This subtask could not be added")
                return
            entry.set_text("")
            self.app.task_changed()

        entry.connect("activate", create)
        add.append(icon_button("list-add-symbolic", "Add subtask", create))
        group.append(add)
        return group

    def date_row(self, title, value):
        row = Adw.ActionRow(title=title)
        calendar_widget = Gtk.Calendar()
        button = Gtk.MenuButton(label=short_date(value) if value else "Choose", valign=Gtk.Align.CENTER)
        popover = Gtk.Popover()
        popover.set_child(calendar_widget)
        button.set_popover(popover)
        button.stamp = value
        if value:
            current = date.fromisoformat(value)
            calendar_widget.select_day(GLib.DateTime.new_local(current.year, current.month, current.day, 12, 0, 0))

        def date_selected(widget):
            stamp = widget.get_date().format("%F")
            button.stamp = stamp
            button.set_label(short_date(stamp))
            popover.popdown()

        def clear_date(*_args):
            button.stamp = None
            button.set_label("Choose")

        calendar_widget.connect("day-selected", date_selected)
        clear = icon_button("edit-clear-symbolic", f"Clear {title.lower()}", clear_date)
        clear.set_valign(Gtk.Align.CENTER)
        row.add_suffix(button)
        row.add_suffix(clear)
        return row, button

    def time_row(self, reminder):
        value = reminder.strftime("%H:%M") if reminder else "09:00"
        row = Adw.EntryRow(title="Reminder time (HH:MM)", text=value)
        picker = Gtk.MenuButton(icon_name="alarm-symbolic", tooltip_text="Choose reminder time",
                                valign=Gtk.Align.CENTER)
        picker.add_css_class("flat")
        row.add_suffix(picker)
        popover = Gtk.Popover()
        picker.set_popover(popover)
        panel = margins(box(True, 10), 10)
        popover.set_child(panel)
        counters = box(spacing=8)
        panel.append(counters)

        def add_spin(name, maximum):
            field = box(True, 4)
            field.append(label(name, "caption"))
            spin = Gtk.SpinButton.new_with_range(0, maximum, 1)
            spin.set_numeric(True)
            spin.set_width_chars(2)
            spin.set_wrap(True)
            spin.update_property([Gtk.AccessibleProperty.LABEL], [name])
            field.append(spin)
            counters.append(field)
            return spin

        hours = add_spin("Hour", 23)
        minutes = add_spin("Minute", 59)
        use = Gtk.Button(label="Set Time", halign=Gtk.Align.END)
        use.add_css_class("suggested-action")
        panel.append(use)
        popover.set_default_widget(use)

        def show(*_args):
            try:
                selected = datetime.strptime(row.get_text().strip(), "%H:%M")
            except ValueError:
                selected = datetime.strptime(value, "%H:%M")
            hours.set_value(selected.hour)
            minutes.set_value(selected.minute)

        def apply(*_args):
            hours.update()
            minutes.update()
            row.set_text(f"{hours.get_value_as_int():02d}:{minutes.get_value_as_int():02d}")
            popover.popdown()

        popover.connect("show", show)
        use.connect("clicked", apply)
        return row

    def build_editor(self, task):
        empty(self.editor)
        self.subtask_rows = None
        microsoft_step = task["account_kind"] == "microsoft" and (task["parent_id"] or task["parent_uid"])
        if parent := self.tasks_by_id.get(task["parent_id"]):
            back = Gtk.Button(label=f"Parent: {parent['title']}", halign=Gtk.Align.FILL)
            back.add_css_class("flat")
            back.get_child().set_ellipsize(Pango.EllipsizeMode.END)
            back.connect("clicked", lambda *_: self.open_task(parent["id"]))
            self.editor.append(back)
        identity = Adw.PreferencesGroup()
        title = Adw.EntryRow(title="Title", text=task["title"])
        identity.add(title)
        self.editor.append(identity)
        fields = Adw.PreferencesGroup()
        completed = Adw.SwitchRow(title="Completed", active=bool(task["completed"]))
        fields.add(completed)
        if not microsoft_step:
            due_row, due = self.date_row("Due date", task["due"])
            fields.add(due_row)
            repeat_choices = list(REPEAT_CHOICES)
            preset = repeat_preset(task["recurrence"], task["due"])
            repeat_index = next((idx for idx, (rule, _) in enumerate(repeat_choices) if rule == preset),
                                len(repeat_choices))
            if repeat_index == len(repeat_choices):
                repeat_choices.append((task["recurrence"], "Custom"))
            repeat = Adw.ComboRow(title="Repeat", model=Gtk.StringList.new([name for _, name in repeat_choices]),
                                  selected=repeat_index)
            fields.add(repeat)
            reminder_time = local_time(task["reminder"]) if task["reminder"] else None
            reminder_row, reminder = self.date_row("Reminder date", reminder_time.date().isoformat() if reminder_time else None)
            fields.add(reminder_row)
            time = self.time_row(reminder_time)
            fields.add(time)
            value = task["priority"]
            choices = [0, 1, 5, 9] + ([value] if value not in (0, 1, 5, 9) else [])
            names = ["None", "High", "Medium", "Low"] + ([f"Priority {value}"] if len(choices) > 4 else [])
            priority = Adw.ComboRow(title="Priority", model=Gtk.StringList.new(names), selected=choices.index(value))
            fields.add(priority)
        self.editor.append(fields)
        if not microsoft_step:
            self.editor.append(self.subtask_section(task["id"]))
            self.editor.append(label("Notes", "heading"))
            notes = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=8, bottom_margin=8,
                                 left_margin=8, right_margin=8)
            notes.get_buffer().set_text(task["notes"])
            notes.update_property([Gtk.AccessibleProperty.LABEL], ["Notes"])
            notes_frame = Gtk.Frame(child=notes)
            notes_frame.set_size_request(-1, 95)
            self.editor.append(notes_frame)
        if task["sync_error"]:
            self.editor.append(label(task["sync_error"], "error", wrap=True))
        buttons = box(spacing=8)
        remove = Gtk.Button(label="Delete")
        remove.add_css_class("destructive-action")
        remove.connect("clicked", lambda *_: self.app.confirm_delete(task["id"], task["title"]))
        buttons.append(remove)
        save = Gtk.Button(label="Save", hexpand=True)
        save.add_css_class("suggested-action")
        buttons.append(save)
        self.editor.append(buttons)

        def save_task(*_args):
            name = title.get_text().strip()
            if not name:
                self.toast("Enter a task title")
                title.grab_focus()
                return
            changes = dict(title=name, completed=int(completed.get_active()))
            if not microsoft_step:
                stamp = None
                if reminder.stamp:
                    value = time.get_text().strip()
                    if (reminder_time and reminder.stamp == reminder_time.date().isoformat()
                            and value == reminder_time.strftime("%H:%M")):
                        stamp = task["reminder"]
                    else:
                        try:
                            wall_time = datetime.strptime(f"{reminder.stamp} {value}", "%Y-%m-%d %H:%M")
                            stamp = wall_time.astimezone(timezone.utc).isoformat(timespec="seconds")
                        except ValueError:
                            self.toast("Enter a reminder time in HH:MM format")
                            time.grab_focus()
                            return
                buf = notes.get_buffer()
                selection = repeat.get_selected()
                recurrence = task["recurrence"] if selection == repeat_index else repeat_choices[selection][0]
                changes.update(notes=buf.get_text(*buf.get_bounds(), False), due=due.stamp,
                               reminder=stamp, priority=choices[priority.get_selected()], recurrence=recurrence)
            changes = {key: value for key, value in changes.items() if task[key] != value}
            if not self.app.change_task(task["id"], changes):
                return
            refreshed = self.store.task(task["id"])
            if refreshed:
                self.build_editor(refreshed)
                self.toast("Task saved")

        save.connect("clicked", save_task)
