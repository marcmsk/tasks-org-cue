import calendar
import json
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from .recurrence import DAY_CODES, FREQUENCIES, REPEAT_CHOICES, RepeatPattern, repeat_description, repeat_pattern


OVERDUE_ICON = "appointment-missed-symbolic"
UNSCHEDULED_ICON = "cue-calendar-off-symbolic"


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


def set_spinner_active(spinner, active):
    """Change spinner state only at activity boundaries.

    Reapplying ``spinning=True`` on every progress notification can restart the
    GTK animation often enough to make it appear stationary.
    """
    if spinner.get_spinning() != active:
        spinner.set_spinning(active)


def list_badge(name, color_class):
    badge = box(spacing=5, valign=Gtk.Align.CENTER, tooltip_text=name)
    badge.add_css_class("cue-list-badge")
    badge.add_css_class(color_class)
    dot = Gtk.Box(valign=Gtk.Align.CENTER)
    dot.add_css_class("cue-list-dot")
    badge.append(dot)
    badge.append(label(name, "caption", single_line_mode=True,
                       max_width_chars=16, ellipsize=Pango.EllipsizeMode.END))
    return badge


def task_due_counts(tasks, today=None):
    """Return open tasks due today and before today, respectively."""
    today = today or date.today().isoformat()
    due_today = overdue = 0
    for task in tasks:
        if task["completed"] or not task["due"]:
            continue
        if task["due"] == today:
            due_today += 1
        elif task["due"] < today:
            overdue += 1
    return due_today, overdue


def task_count_indicator(due_today, overdue, overdue_only=False):
    counts = box(valign=Gtk.Align.CENTER)
    counts.add_css_class("cue-sidebar-count-group")
    description = []
    if due_today and not overdue_only:
        counts.append(label(str(due_today), "cue-sidebar-count",
                            valign=Gtk.Align.CENTER))
        description.append(f"{due_today} due today")
    if due_today and overdue and not overdue_only:
        counts.append(label("/", "cue-sidebar-count-separator",
                            valign=Gtk.Align.CENTER))
    if overdue:
        counts.append(label(str(overdue), "cue-sidebar-count-overdue",
                            valign=Gtk.Align.CENTER))
        description.append(f"{overdue} overdue")
    if not description:
        return None
    accessible = ", ".join(description)
    counts.set_tooltip_text(accessible)
    counts.update_property([Gtk.AccessibleProperty.LABEL], [accessible])
    return counts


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
    today = date.today()
    if day == today:
        return "Today"
    if day == today + timedelta(days=1):
        return "Tomorrow"
    return day.strftime("%a %d %b")


def local_time(stamp):
    return datetime.fromisoformat(stamp).astimezone()


CSS = """
.cue-sidebar { --cue-sidebar-color: var(--sidebar-bg-color); background: var(--cue-sidebar-color); }
.cue-detail { background: var(--secondary-sidebar-bg-color); }
.cue-content { --cue-content-color: var(--window-bg-color); background: var(--cue-content-color); }
.cue-dark .cue-sidebar { --cue-sidebar-color: #262628; }
.cue-dark .cue-detail { background: #252527; }
.cue-dark .cue-content { --cue-content-color: #1d1d1f; }
.cue-sync-warning { color: var(--warning-color, #955a08); }
.cue-sync-indicator { min-width: 32px; min-height: 32px; padding: 0; border-radius: 9999px; }
.cue-sync-indicator image { -gtk-icon-size: 12px; }
.cue-sync-indicator spinner { min-width: 16px; min-height: 16px; -gtk-icon-size: 16px; }
.cue-calendar-heading > button { min-height: 28px; padding: 2px 6px; }
.cue-calendar-heading image { opacity: .55; }
.cue-calendar-month-selected {
    background: color-mix(in srgb, var(--accent-bg-color) 24%, transparent);
}
.cue-calendar-day { padding: 0; min-width: 32px; min-height: 34px; border-radius: 8px; font-weight: normal; }
.cue-calendar-day .cue-numeral { font-variant-numeric: tabular-nums; }
.cue-calendar-priority-flag { color: var(--error-color, #c01c28); }
.cue-calendar-day.cue-selected { background: var(--accent-bg-color); color: var(--accent-fg-color); }
.cue-calendar-day.cue-today.cue-selected { background: transparent; }
.cue-calendar-day .cue-today-marker {
    background: var(--cue-list-color, #d1d1d5); color: #252527;
    min-width: 32px; min-height: 32px; border-radius: 16px;
}
.cue-dark .cue-calendar-day .cue-today-marker { background: var(--cue-list-color, #a4a4aa); }
.cue-calendar-day.cue-selected .cue-today-marker {
    background: var(--accent-bg-color); color: var(--accent-fg-color);
}
.cue-calendar-day.cue-today:not(.cue-selected) .cue-workload { color: #36363a; }
.cue-calendar-day:not(.cue-today):not(.cue-selected) .cue-workload { opacity: .38; }
.cue-calendar-day.cue-past:not(.cue-selected):not(:hover):not(:focus-visible) .cue-numeral { opacity: .40; }
.cue-calendar-day.cue-empty:not(.cue-selected):not(:hover):not(:focus-visible) .cue-numeral { opacity: .65; }
.cue-sidebar-row { padding: 0 8px; min-height: 34px; font-weight: normal; }
.cue-sidebar-count, .cue-sidebar-count-separator, .cue-sidebar-count-overdue {
    font-variant-numeric: tabular-nums; font-weight: 600;
}
.cue-sidebar-count-group {
    min-height: 14px; padding: 2px 8px; border-radius: 9999px;
    background: color-mix(in srgb, currentColor 8%, transparent);
}
.cue-sidebar-count, .cue-sidebar-count-separator { opacity: .4; }
.cue-sidebar-count-overdue { color: var(--warning-color, #e5a50a); opacity: .68; }
.cue-sidebar-heading { min-height: 34px; }
.cue-section-heading, .cue-editor .title {
    color: alpha(currentColor, .58); font-size: .88em; font-weight: 600;
}
.cue-sidebar-calendar {
    margin-bottom: 12px; padding: 6px 0 10px; border-radius: 12px;
    background-color: color-mix(in srgb, currentColor 4%, transparent);
}
.cue-sidebar-list { border-radius: 8px; }
.cue-sidebar-list.cue-sidebar-hover { background: color-mix(in srgb, currentColor 8%, transparent); }
.cue-sidebar-row.cue-scope-selected, .cue-sidebar-list.cue-scope-selected {
    background: color-mix(in srgb, var(--accent-bg-color) 38%, transparent);
}
.cue-sidebar-list > button.cue-sidebar-row:hover,
.cue-sidebar-list.cue-scope-selected > button.cue-sidebar-row { background: transparent; }
button.cue-sidebar-control, menubutton.cue-sidebar-control > button { opacity: 0; }
.cue-sidebar-control, .cue-sidebar-control > button { min-width: 24px; min-height: 26px; padding: 0 3px; }
.cue-sidebar-control image { -gtk-icon-size: 13px; }
.cue-account-name-fade {
    background-image: linear-gradient(to right, alpha(var(--cue-sidebar-color), 0), var(--cue-sidebar-color));
}
.cue-sidebar-hover button.cue-sidebar-control, .cue-sidebar-hover menubutton.cue-sidebar-control > button,
button.cue-sidebar-control:focus-visible, menubutton.cue-sidebar-control > button:focus-visible,
.cue-hidden-list .cue-list-visibility { opacity: 1; }
.cue-c0 { --cue-list-color: #62a0ea; } .cue-c1 { --cue-list-color: #8ff0a4; }
.cue-c2 { --cue-list-color: #c061cb; } .cue-c3 { --cue-list-color: #ffbe6f; }
.cue-c4 { --cue-list-color: #99c1f1; } .cue-c5 { --cue-list-color: #e66c70; }
.cue-c6 { --cue-list-color: #38adad; } .cue-c7, .cue-list-local { --cue-list-color: #949390; }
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
.cue-task-row.cue-task-overdue {
    --cue-overdue-tint: color-mix(in srgb, var(--warning-color, #955a08) 12%, transparent);
    background-image: linear-gradient(var(--cue-overdue-tint), var(--cue-overdue-tint));
}
.cue-task-horizon-month .cue-task-row {
    --cue-horizon-tint: rgba(0, 0, 0, .06);
    background-image: linear-gradient(var(--cue-horizon-tint), var(--cue-horizon-tint));
}
.cue-task-horizon-later .cue-task-row {
    --cue-horizon-tint: rgba(0, 0, 0, .12);
    background-image: linear-gradient(var(--cue-horizon-tint), var(--cue-horizon-tint));
}
.cue-dark .cue-task-horizon-month .cue-task-row { --cue-horizon-tint: rgba(0, 0, 0, .14); }
.cue-dark .cue-task-horizon-later .cue-task-row { --cue-horizon-tint: rgba(0, 0, 0, .26); }
.cue-task-timeline-line {
    --cue-timeline-end: rgba(0, 0, 0, .12);
    min-width: 1px;
    background-image: linear-gradient(to bottom, alpha(currentColor, .16), var(--cue-timeline-end));
}
.cue-dark .cue-task-timeline-line { --cue-timeline-end: rgba(0, 0, 0, .26); }
.cue-task-timeline .cue-task-section-heading {
    background-color: var(--cue-content-color); padding: 2px 6px 2px 0;
}
.cue-task-timeline .cue-task-section-count { font-size: .94em; }
.cue-task-timeline > .boxed-list { margin-left: 51px; }
.cue-task-due-today { color: color-mix(in srgb, var(--warning-color, #955a08) 65%, var(--window-fg-color)); }
.cue-task-row.cue-task-selected { background: color-mix(in srgb, var(--accent-bg-color) 33%, transparent); }
.cue-task-row.cue-subtask-drop-before { box-shadow: inset 0 2px var(--accent-bg-color); }
.cue-task-row.cue-subtask-drop-after { box-shadow: inset 0 -2px var(--accent-bg-color); }
.cue-editor-field, .cue-editor-field textview, .cue-editor-field textview text {
    transition: background-color 450ms ease-out;
}
.cue-editor-field.cue-field-saved,
.cue-editor-field.cue-field-saved textview,
.cue-editor-field.cue-field-saved textview text {
    background-color: color-mix(in srgb, var(--accent-bg-color) 20%, transparent);
    transition-duration: 0ms;
}
.cue-search-button { min-width: 30px; min-height: 30px; padding: 0; opacity: .68; }
.cue-search-button:hover, .cue-search-button:focus-visible { opacity: 1; }
.cue-search-entry { min-height: 30px; padding-right: 7px; }
"""


class MiniCalendar(Gtk.Box):
    def __init__(self, changed):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.month = date.today().replace(day=1)
        self.selection = date.today()
        self.list_color = None
        self.changed = changed
        self.tasks = []
        toolbar = box(spacing=4)
        toolbar.append(icon_button("go-previous-symbolic", "Previous month", lambda *_: self.change_month(-1)))
        heading_button = Gtk.MenuButton(hexpand=True, has_frame=False, tooltip_text="Choose month and year")
        heading_button.add_css_class("cue-calendar-heading")
        heading_content = box(spacing=5, halign=Gtk.Align.CENTER)
        self.heading = label("", "heading")
        self.heading.set_xalign(0.5)
        heading_content.append(self.heading)
        heading_content.append(Gtk.Image(icon_name="pan-down-symbolic"))
        heading_button.set_child(heading_content)
        month_popover = Gtk.Popover()
        picker = margins(box(True, 8), 10)
        month_popover.set_child(picker)
        heading_button.set_popover(month_popover)
        year_line = box(spacing=8)
        year_line.append(label("Year", "cue-section-heading", hexpand=True, valign=Gtk.Align.CENTER))
        year_picker = Gtk.SpinButton.new_with_range(1, 9999, 1)
        year_picker.set_numeric(True)
        year_picker.set_width_chars(4)
        year_picker.update_property([Gtk.AccessibleProperty.LABEL], ["Year"])
        year_line.append(year_picker)
        picker.append(year_line)
        months = Gtk.Grid(column_homogeneous=True, row_homogeneous=True, column_spacing=2, row_spacing=2)
        picker.append(months)
        month_buttons = {}

        def choose_month(_button, number):
            year_picker.update()
            self.month = date(year_picker.get_value_as_int(), number, 1)
            month_popover.popdown()
            self.render()

        for number, name in enumerate(calendar.month_abbr[1:], 1):
            option = Gtk.Button(label=name)
            option.add_css_class("flat")
            option.connect("clicked", choose_month, number)
            months.attach(option, (number - 1) % 3, (number - 1) // 3, 1, 1)
            month_buttons[number] = option

        picker.append(Gtk.Separator())
        today_button = Gtk.Button(label="Today")
        today_button.add_css_class("flat")

        def choose_today(*_args):
            month_popover.popdown()
            self.changed(date.today())

        today_button.connect("clicked", choose_today)
        picker.append(today_button)

        def show_picker(*_args):
            year_picker.set_value(self.month.year)
            for number, option in month_buttons.items():
                if number == self.month.month:
                    option.add_css_class("cue-calendar-month-selected")
                else:
                    option.remove_css_class("cue-calendar-month-selected")

        month_popover.connect("show", show_picker)
        toolbar.append(heading_button)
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

    def select(self, day, *, list_color=None):
        self.selection = day
        self.list_color = list_color
        if day:
            self.month = day.replace(day=1)
        self.render()

    def render(self):
        empty(self.grid)
        today = date.today()
        due = Counter(task["due"] for task in self.tasks if task["due"])
        completed = Counter(task["due"] for task in self.tasks if task["due"] and task["completed"])
        high_priority = {
            task["due"] for task in self.tasks
            if task["due"] and not task["completed"] and 0 < task["priority"] < 5
        }
        self.heading.set_label(self.month.strftime("%B %Y"))
        for column, name in enumerate(calendar.day_abbr):
            weekday = label(name[0], "caption", "dim-label")
            weekday.set_xalign(0.5)
            self.grid.attach(weekday, column, 0, 1, 1)
        first, length = calendar.monthrange(self.month.year, self.month.month)
        for n in range(1, length + 1):
            day = self.month.replace(day=n)
            is_today = day == today
            stamp = day.isoformat()
            done = completed[stamp]
            remaining = due[stamp] - done
            urgent = stamp in high_priority
            tip = (f"Today · {done} of {due[stamp]} completed" if is_today else
                   f"{day.strftime('%A %d %B')} · {remaining} open {'task' if remaining == 1 else 'tasks'}")
            if urgent:
                tip += " · High priority"
            button = Gtk.Button(tooltip_text=tip)
            button.update_property([Gtk.AccessibleProperty.LABEL], [tip])
            button.add_css_class("flat")
            button.add_css_class("cue-calendar-day")
            if day == self.selection:
                button.add_css_class("cue-selected")
            if is_today:
                button.add_css_class("cue-today")
            elif day < today:
                button.add_css_class("cue-past")
            elif not remaining:
                button.add_css_class("cue-empty")
            numeral = label(str(n), "cue-numeral")
            numeral.set_xalign(0.5)
            numeral.set_valign(Gtk.Align.CENTER)
            overlay = Gtk.Overlay(child=numeral)
            if is_today or (day > today and remaining):
                if is_today:
                    overlay.add_css_class("cue-today-marker")
                    if self.list_color is not None:
                        overlay.add_css_class(f"cue-c{self.list_color}")
                    overlay.set_halign(Gtk.Align.CENTER)
                    overlay.set_valign(Gtk.Align.CENTER)
                if remaining:
                    marks = Gtk.DrawingArea(can_target=False)
                    marks.add_css_class("cue-workload")
                    marks.set_draw_func(self.draw_workload, remaining)
                    overlay.add_overlay(marks)
            if urgent:
                flag = Gtk.DrawingArea(width_request=7, height_request=7, can_target=False,
                                       halign=Gtk.Align.END, valign=Gtk.Align.START)
                flag.set_margin_top(3)
                flag.set_margin_end(3)
                flag.add_css_class("cue-calendar-priority-flag")
                flag.set_draw_func(self.draw_priority_flag)
                overlay.add_overlay(flag)
            button.set_child(overlay)
            button.connect("clicked", lambda _button, selected=day: self.changed(selected))
            position = first + n - 1
            self.grid.attach(button, position % 7, position // 7 + 1, 1, 1)

    @staticmethod
    def draw_workload(widget, ctx, width, height, remaining):
        x, y = width / 2, height / 2
        color = widget.get_color()
        ctx.set_line_cap(1)
        ctx.set_source_rgba(color.red, color.green, color.blue, color.alpha)
        ctx.set_line_width(1.45)
        half = min(10, remaining * 2)
        ctx.move_to(x - half, y + 10)
        ctx.line_to(x + half, y + 10)
        ctx.stroke()

    @staticmethod
    def draw_priority_flag(widget, ctx, width, height):
        color = widget.get_color()
        ctx.set_source_rgba(color.red, color.green, color.blue, color.alpha)
        ctx.move_to(0, 0)
        ctx.line_to(width, 0)
        ctx.line_to(width, height)
        ctx.close_path()
        ctx.fill()


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Cue", default_width=1150, default_height=760)
        self.set_size_request(375, 420)
        self.app = app
        self.store = app.store
        saved = self.store.setting("last-task-view", {})
        scope = saved.get("scope", "today")
        self.scope = tuple(scope) if isinstance(scope, list) else scope
        self.day = None
        if self.scope == "today":
            self.day = date.today()
        elif self.scope == "date":
            self.day = date.fromisoformat(saved["date"])
        self.task_id = None
        self.cache = []
        self.tasks_by_id = {}
        self.children = {}
        self.categories = {}
        self.collapsed_groups = set(self.store.setting("collapsed-list-groups", []))
        self.collapsed_task_sections = set(self.store.setting("collapsed-task-sections", []))
        self.completed_collapsed = self.store.setting("completed-collapsed", False)
        self.subtask_rows = None
        self.editor_update = None
        self.editor_commits = []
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
        menu = Gtk.MenuButton(icon_name="open-menu-symbolic", tooltip_text="Menu",
                              menu_model=app.main_menu())
        menu.add_css_class("flat")
        header.pack_end(menu)
        self.sync_indicator = Gtk.Button(action_name="app.sync-status")
        self.sync_indicator.add_css_class("flat")
        self.sync_indicator.add_css_class("cue-sync-indicator")
        self.sync_spinner = Gtk.Spinner(width_request=16, height_request=16,
                                        halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.sync_spinner_view = Gtk.CenterBox(center_widget=self.sync_spinner)
        self.sync_warning = Gtk.Image(icon_name="dialog-warning-symbolic")
        self.sync_warning.set_pixel_size(12)
        self.sync_warning.add_css_class("cue-sync-warning")
        header.pack_end(self.sync_indicator)
        self.update_sync_indicator()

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

        side = margins(box(True), 10)
        side.add_css_class("cue-sidebar")
        side_scroller = scrolled(side)
        side_scroller.add_css_class("cue-sidebar")
        self.left.set_sidebar(side_scroller)
        self.calendar = MiniCalendar(self.select_day)
        self.calendar.add_css_class("cue-sidebar-calendar")
        side.append(self.calendar)
        self.navigation = box(True, 2)
        side.append(self.navigation)

        main = box(True)
        main.add_css_class("cue-content")
        self.right.set_content(main)
        task_header = Adw.Clamp(maximum_size=860, tightening_threshold=520)
        title_block = margins(box(spacing=12), 20)
        title_block.set_margin_bottom(0)
        self.title = label("Today", "title-1", single_line_mode=True, ellipsize=Pango.EllipsizeMode.END,
                           hexpand=True, valign=Gtk.Align.START)
        title_block.append(self.title)
        title_block.append(self.build_search())
        task_header.set_child(title_block)
        main.append(task_header)
        page = Adw.Clamp(maximum_size=860, tightening_threshold=520)
        self.task_groups = margins(box(True, 14), 20)
        self.task_groups.set_margin_top(12)
        line_layer = box()
        line_layer.append(Gtk.Box(width_request=38))
        self.task_timeline = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL, halign=Gtk.Align.START,
                                           valign=Gtk.Align.FILL, can_target=False, visible=False)
        self.task_timeline.add_css_class("cue-task-timeline-line")
        self.task_timeline.set_margin_top(12)
        line_layer.append(self.task_timeline)
        line_layer.append(Gtk.Box(hexpand=True))
        task_overlay = Gtk.Overlay(child=line_layer)
        task_overlay.add_overlay(self.task_groups)
        task_overlay.set_measure_overlay(self.task_groups, True)
        page.set_child(task_overlay)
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

        detail = box(True)
        detail.add_css_class("cue-detail")
        self.right.set_sidebar(detail)
        details_header = margins(box(spacing=8), 10)
        details_header.set_margin_bottom(4)
        details_header.append(label("Task Details", "heading", hexpand=True))
        details_header.append(icon_button("window-close-symbolic", "Close details", self.close_details))
        detail.append(details_header)
        self.editor = margins(box(True, 14), 12)
        self.editor.set_margin_top(4)
        self.editor.add_css_class("cue-editor")
        detail.append(scrolled(self.editor))
        self.theme_changed(Adw.StyleManager.get_default())
        self.refresh()

    def theme_changed(self, manager):
        if manager.get_dark():
            self.add_css_class("cue-dark")
        else:
            self.remove_css_class("cue-dark")
        self.calendar.queue_draw()

    def update_sync_indicator(self):
        enabled = self.store.setting("show-sync-indicator", True)
        active = enabled and self.app.sync_cancelled is not None
        warning = enabled and not active and self.app.has_sync_issues()
        if active or warning:
            child = self.sync_spinner_view if active else self.sync_warning
            if self.sync_indicator.get_child() is not child:
                # Parent the spinner before starting it so its frame clock is
                # available from the beginning of the sync.
                self.sync_indicator.set_child(child)
            status = "Syncing tasks. Open Sync Status" if active else "Sync needs attention. Open Sync Status"
            self.sync_indicator.set_tooltip_text(status)
            self.sync_indicator.update_property([Gtk.AccessibleProperty.LABEL], [status])
        set_spinner_active(self.sync_spinner, active)
        self.sync_indicator.set_visible(active or warning)

    def sidebar_size_changed(self, split, _prop):
        split.set_show_sidebar(not split.get_collapsed())

    def toggle_sidebar(self, *_):
        self.left.set_show_sidebar(not self.left.get_show_sidebar())

    def build_search(self):
        self.search_control = Gtk.Stack(hhomogeneous=False, valign=Gtk.Align.START, margin_top=10)
        search_icon = "system-search-symbolic"
        button = icon_button(search_icon, "Search tasks", self.focus_search)
        button.add_css_class("cue-search-button")
        self.search_control.add_child(button)
        self.search = Gtk.Entry(placeholder_text="Filter tasks…", width_chars=18,
                                secondary_icon_name=search_icon, secondary_icon_tooltip_text="Search tasks")
        self.search.add_css_class("cue-search-entry")
        self.search.update_property([Gtk.AccessibleProperty.LABEL], ["Filter tasks"])
        self.search_control.add_child(self.search)

        def icon_clicked(entry, _position):
            if entry.get_text():
                entry.set_text("")
            entry.grab_focus()

        self.search.connect("icon-release", icon_clicked)

        def changed(entry):
            has_text = bool(entry.get_text())
            entry.set_icon_from_icon_name(Gtk.EntryIconPosition.SECONDARY,
                                          "edit-clear-symbolic" if has_text else search_icon)
            entry.set_icon_tooltip_text(Gtk.EntryIconPosition.SECONDARY,
                                        "Clear search" if has_text else "Search tasks")
            self.render_tasks()

        def collapse_empty_search(*_args):
            if not self.search.get_text():
                self.search_control.set_visible_child(button)

        motion = Gtk.EventControllerMotion()
        motion.connect("enter", lambda *_: self.search_control.set_visible_child(self.search))
        motion.connect("leave", collapse_empty_search)
        self.search_control.add_controller(motion)
        focus = Gtk.EventControllerFocus()

        def focus_left(*_args):
            if not motion.contains_pointer():
                collapse_empty_search()

        focus.connect("leave", focus_left)
        self.search.add_controller(focus)

        def search_key(_controller, keyval, _keycode, _state):
            if keyval != Gdk.KEY_Escape:
                return False
            self.search.set_text("")
            collapse_empty_search()
            button.grab_focus()
            return True

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", search_key)
        self.search.add_controller(keys)
        self.search.connect("changed", changed)
        return self.search_control

    def focus_search(self, *_):
        self.search_control.set_visible_child(self.search)
        self.search.grab_focus()

    def toast(self, message):
        self.root.add_toast(Adw.Toast(title=message))

    def close_window(self, *_):
        self.flush_editor()
        self.app.closing_window(self)
        return False

    def save_view(self):
        view = {"scope": self.scope}
        if self.scope == "date":
            view["date"] = self.day.isoformat()
        self.store.set_setting("last-task-view", view)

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
        pending = self.app.pending_list_deletions
        self.lists = [item for item in self.store.lists() if item["id"] not in pending]
        self.lists_by_id = {item["id"]: item for item in self.lists}
        self.hidden_lists = {item["id"] for item in self.lists if item["hidden"]} | pending
        self.show_hidden = self.app.lookup_action("show-hidden-lists").get_state().get_boolean()
        self.show_reminders = self.store.setting("show-reminders-view", True)
        self.show_overdue = self.store.setting("show-overdue-view", False)
        self.show_unscheduled = self.store.setting("show-unscheduled-view", False)
        self.cache = [task for task in self.store.tasks() if task["list_id"] not in pending]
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
        for children in self.children.values():
            children.sort(key=lambda child: (child["sort_order"], child["title"].casefold(), child["id"]))
        list_selected = self.scope in self.lists_by_id and (self.show_hidden or self.scope not in self.hidden_lists)
        tag_selected = isinstance(self.scope, tuple) and self.scope[1] in self.categories.get(self.scope[0], {})
        views = {"today", "upcoming", "all", "date"}
        if self.show_reminders:
            views.add("reminders")
        if self.show_overdue:
            views.add("overdue")
        if self.show_unscheduled:
            views.add("unscheduled")
        if not (list_selected or tag_selected or self.scope in views):
            self.scope = "today"
            self.day = date.today()
        if self.task_id and self.task_id not in self.tasks_by_id:
            self.right.set_show_sidebar(False)
            self.task_id = None
            self.subtask_rows = None
            self.editor_update = None
            self.editor_commits.clear()
        if self.editor_update:
            self.editor_update(self.tasks_by_id[self.task_id])
        self.day_stamp = date.today()
        self.calendar.tasks = self.visible_tasks
        current_list = self.lists_by_id.get(self.scope)
        self.calendar.select(self.day, list_color=current_list["color"] if current_list else None)
        self.render_sidebar()
        self.render_tasks()
        self.render_subtasks()

    def sidebar_row(self, text, key, icon=None, item=None, counts=None, overdue_only=False):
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
        row.append(label(text, max_width_chars=16, ellipsize=Pango.EllipsizeMode.END))
        if counts:
            due_today, overdue = counts
            if indicator := task_count_indicator(due_today, overdue, overdue_only):
                row.append(indicator)
        row.append(Gtk.Box(hexpand=True))
        button.set_child(row)
        button.connect("clicked", lambda *_: self.select_scope(key))
        widget = button if item is None else self.list_sidebar_row(button, item)
        if self.scope == key:
            widget.add_css_class("cue-scope-selected")
        return widget

    def reveal_sidebar_controls(self, widget, changed=None):
        def hover(controller, inside):
            widget = controller.get_widget()
            if inside:
                widget.add_css_class("cue-sidebar-hover")
            else:
                widget.remove_css_class("cue-sidebar-hover")
            if changed:
                changed(inside)

        motion = Gtk.EventControllerMotion()
        motion.connect("enter", lambda controller, *_: hover(controller, True))
        motion.connect("leave", lambda controller, *_: hover(controller, False))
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
        favorite_label = "Remove from Favorites" if item["favorite"] else "Add to Favorites"
        menu = Gio.Menu()
        for title, action in (("List Color…", "app.list-color"), (visibility_label, "app.toggle-list-hidden"),
                              (favorite_label, "app.toggle-list-favorite")):
            entry = Gio.MenuItem.new(title, None)
            entry.set_action_and_target_value(action, action_target)
            menu.append_item(entry)
        context_menu = Gio.Menu()
        context_menu.append_section(None, menu)
        delete = Gio.MenuItem.new("Delete List…", None)
        delete.set_icon(Gio.ThemedIcon.new("edit-delete-symbolic"))
        delete.set_action_and_target_value("app.delete-list", action_target)
        destructive = Gio.Menu()
        destructive.append_item(delete)
        context_menu.append_section(None, destructive)
        gear = Gtk.MenuButton(icon_name="emblem-system-symbolic", tooltip_text="List Settings",
                              menu_model=context_menu, has_frame=False, valign=Gtk.Align.CENTER)
        gear.add_css_class("cue-sidebar-control")
        row.append(gear)
        visibility = icon_button("view-conceal-symbolic" if hidden else "view-reveal-symbolic", visibility_label)
        visibility.set_action_target_value(action_target)
        visibility.set_action_name("app.toggle-list-hidden")
        visibility.set_valign(Gtk.Align.CENTER)
        visibility.add_css_class("cue-sidebar-control")
        visibility.add_css_class("cue-list-visibility")
        row.append(visibility)
        star = icon_button("starred-symbolic" if item["favorite"] else "non-starred-symbolic", favorite_label)
        star.set_action_target_value(action_target)
        star.set_action_name("app.toggle-list-favorite")
        star.set_valign(Gtk.Align.CENTER)
        star.add_css_class("cue-sidebar-control")
        row.append(star)

        def popup_context(*_args):
            gear.popup()

        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        click.connect("pressed", popup_context)
        button.add_controller(click)
        return row

    def sidebar_group(self, title, lists, account=None):
        group_id = account["id"] if account else "local"
        heading = box(spacing=4)
        heading.add_css_class("cue-sidebar-heading")
        heading.set_margin_top(12)
        heading.set_margin_start(8)
        name = label(title, "heading", "cue-section-heading", single_line_mode=True,
                     ellipsize=Pango.EllipsizeMode.END)
        identity = account["username"] if account else ""
        title_overlay = Gtk.Overlay(child=name, hexpand=True)
        fade = Gtk.Box(width_request=22, halign=Gtk.Align.END, can_target=False, visible=False)
        fade.add_css_class("cue-account-name-fade")
        title_overlay.add_overlay(fade)
        heading.append(title_overlay)
        add = icon_button("list-add-symbolic", f"Add List to {title}", lambda *_: self.app.new_list(account))
        add.add_css_class("cue-sidebar-control")
        heading.append(add)

        def hover(inside):
            show_identity = bool(inside and identity and identity != title)
            name.set_label(identity if show_identity else title)
            name.set_tooltip_text(identity if show_identity else None)
            fade.set_visible(show_identity)

        self.reveal_sidebar_controls(heading, hover)
        self.navigation.append(heading)
        body = box(True, 2)
        for item in lists:
            counts = task_due_counts(task for task in self.cache if task["list_id"] == item["id"])
            body.append(self.sidebar_row(item["name"], item["id"], item=item, counts=counts))
        if account and (tags := self.categories.get(group_id)):
            tag_title = label("Categories", "heading", "cue-section-heading")
            tag_title.set_margin_start(10)
            body.append(tag_title)
            for tag in sorted(tags, key=str.casefold):
                tagged = tags[tag]
                counts = task_due_counts(task for task in self.cache if task["id"] in tagged)
                body.append(self.sidebar_row(tag, (group_id, tag), "bookmark-new-symbolic", counts=counts))
        self.navigation.append(body)

        def set_expanded():
            expanded = group_id not in self.collapsed_groups
            body.set_visible(expanded)
            collapse.set_icon_name("pan-down-symbolic" if expanded else "pan-end-symbolic")
            collapse.set_tooltip_text("Collapse Lists" if expanded else "Expand Lists")
            collapse.update_state([Gtk.AccessibleState.EXPANDED], [expanded])

        def toggle(*_args):
            self.collapsed_groups.symmetric_difference_update({group_id})
            self.store.set_setting("collapsed-list-groups", sorted(self.collapsed_groups))
            set_expanded()

        collapse = icon_button("pan-down-symbolic", "Collapse Lists", toggle)
        collapse.add_css_class("cue-sidebar-control")
        collapse.set_sensitive(body.get_first_child() is not None)
        heading.append(collapse)
        set_expanded()

    def render_sidebar(self):
        empty(self.navigation)
        combined_counts = task_due_counts(self.visible_tasks)
        for text, key, icon in [("Today", "today", "x-office-calendar-symbolic"),
                                ("Upcoming", "upcoming", "go-next-symbolic"),
                                ("All Tasks", "all", "view-list-symbolic")]:
            counts = combined_counts if key == "today" else None
            self.navigation.append(self.sidebar_row(text, key, icon, counts=counts))
        if self.show_reminders and (
            self.scope == "reminders"
            or any(item["list_id"] not in self.hidden_lists for item in self.store.active_reminders())
        ):
            self.navigation.append(self.sidebar_row("Reminders", "reminders", "alarm-symbolic"))
        if self.show_overdue:
            self.navigation.append(self.sidebar_row("Overdue", "overdue", OVERDUE_ICON,
                                                    counts=combined_counts, overdue_only=True))
        if self.show_unscheduled:
            self.navigation.append(self.sidebar_row("Unscheduled", "unscheduled", UNSCHEDULED_ICON))
        visible = [item for item in self.lists if self.show_hidden or item["id"] not in self.hidden_lists]
        if favorites := [item for item in visible if item["favorite"]]:
            heading = box()
            heading.add_css_class("cue-sidebar-heading")
            heading.set_margin_start(8)
            heading.set_margin_top(12)
            heading.append(label("Favorites", "heading", "cue-section-heading"))
            self.navigation.append(heading)
            for item in favorites:
                counts = task_due_counts(task for task in self.cache if task["list_id"] == item["id"])
                self.navigation.append(self.sidebar_row(item["name"], item["id"], item=item, counts=counts))
        other_lists = [item for item in visible if not item["favorite"]]
        self.sidebar_group("On This Device", [item for item in other_lists if not item["account_id"]])
        for account in self.store.accounts():
            account_id = account["id"]
            self.sidebar_group(account["name"], [item for item in other_lists if item["account_id"] == account_id], account)
        add_account = icon_button("list-add-symbolic", "Add Account", lambda *_: self.app.add_account())
        add_account.set_halign(Gtk.Align.START)
        self.navigation.append(add_account)

    def render_tasks(self):
        empty(self.task_groups)
        can_add = self.scope != "overdue" and not isinstance(self.scope, tuple)
        self.quick_bar.set_visible(can_add)
        today = date.today().isoformat()
        needle = " ".join(self.search.get_text().casefold().split())
        current_list = self.lists_by_id.get(self.scope)
        tasks = self.cache if current_list and current_list["hidden"] else self.visible_tasks
        show_timeline = current_list is not None and self.store.setting("show-list-timeline", True)
        if show_timeline:
            self.task_groups.add_css_class("cue-task-timeline")
        else:
            self.task_groups.remove_css_class("cue-task-timeline")
        self.task_timeline.set_visible(show_timeline)
        if needle:
            tasks = [task for task in tasks if needle in " ".join((task["title"] + " " + task["notes"]).casefold().split())]
        show_list_badge = current_list is None
        if self.scope in ("today", "overdue"):
            overdue = [t for t in tasks if t["due"] and t["due"] < today and not t["completed"]]
            if self.scope == "overdue":
                name, groups = "Overdue", [("", overdue)]
            else:
                name, groups = "Today", [
                    ("Overdue", overdue),
                    ("", [t for t in tasks if t["due"] == today and not t["completed"]]),
                    ("Completed", [t for t in tasks if t["due"] == today and t["completed"]]),
                ]
        elif self.scope == "upcoming":
            name, groups = "Upcoming", []
            index = {}
            for task in tasks:
                if not task["completed"] and task["due"] and task["due"] > today:
                    index.setdefault(task["due"], []).append(task)
            groups = [(short_date(due), items) for due, items in index.items()]
        elif self.scope == "reminders":
            active = {item["id"] for item in self.store.active_reminders()}
            name, groups = "Reminders", self.task_sections(t for t in tasks if t["id"] in active)
        else:
            if self.scope == "date":
                name = self.day.strftime("%A, %d %B")
                day = self.day.isoformat()
                current = [task for task in tasks if task["due"] == day]
            elif self.scope == "unscheduled":
                name = "Unscheduled"
                current = [task for task in tasks if not task["due"]]
            elif isinstance(self.scope, tuple):
                account_id, name = self.scope
                tagged = self.categories.get(account_id, {}).get(name, set())
                current = [task for task in tasks if task["id"] in tagged]
            else:
                name = current_list["name"] if current_list else "All Tasks"
                current = [t for t in tasks if (needle or not t["parent_id"]) and
                           (self.scope == "all" or t["list_id"] == self.scope)]
            groups = self.task_sections(current, group_overdue=self.scope == "all" or current_list is not None,
                                        group_due_today=current_list is not None,
                                        group_future=current_list is not None)
        self.title.set_label(name)
        for heading, items in groups:
            if not items:
                continue
            rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            rows.add_css_class("boxed-list")
            if heading == "This month":
                rows.add_css_class("cue-task-horizon-month")
            elif heading in ("Later", "Completed"):
                rows.add_css_class("cue-task-horizon-later")
            rows.connect("row-activated", self.toggle_task_details)
            if heading == "Completed":
                heading_widget = self.completed_heading(rows, items, show_list_badge)
                self.task_groups.append(self.timeline_heading(heading_widget, show_timeline))
            elif heading in ("This month", "Later"):
                heading_widget = self.collapsible_task_heading(heading, rows, items, show_list_badge)
                self.task_groups.append(self.timeline_heading(heading_widget, show_timeline))
            else:
                if heading:
                    title = label(heading, "heading", "cue-section-heading", "cue-task-section-heading")
                    self.task_groups.append(self.timeline_heading(title, show_timeline))
                self.populate_task_rows(rows, items, show_list_badge)
            self.task_groups.append(rows)
        if not any(items for _, items in groups):
            syncing = self.app.sync_messages.get(current_list["account_id"]) if current_list and not needle else None
            if syncing:
                page = Adw.StatusPage(icon_name="view-refresh-symbolic", title="Syncing tasks…", description=syncing)
            else:
                icon, title = (OVERDUE_ICON, "No overdue tasks") if self.scope == "overdue" else (
                    "object-select-symbolic", "No tasks")
                page = Adw.StatusPage(icon_name=icon, title="No matching tasks" if needle else title,
                                      description="Use the field below to add a task." if can_add and not needle else "")
            page.add_css_class("compact")
            self.task_groups.append(page)

    def task_sections(self, tasks, *, group_overdue=False, group_due_today=False, group_future=False):
        open_tasks, overdue, due_today, completed = [], [], [], []
        this_week, this_month, later = [], [], []
        today_day = date.today()
        today = today_day.isoformat()
        week_end = today_day + timedelta(days=6 - today_day.weekday())
        month_end = today_day.replace(day=calendar.monthrange(today_day.year, today_day.month)[1])
        for task in tasks:
            if task["completed"]:
                completed.append(task)
            elif group_overdue and task["due"] and task["due"] < today:
                overdue.append(task)
            elif group_due_today and task["due"] == today:
                due_today.append(task)
            elif group_future and task["due"]:
                due = date.fromisoformat(task["due"])
                if due <= week_end:
                    this_week.append(task)
                elif due <= month_end:
                    this_month.append(task)
                else:
                    later.append(task)
            else:
                open_tasks.append(task)
        completed.sort(key=lambda task: ((task["completed_at"] or "")
                                         if "completed_at" in task.keys() else ""),
                       reverse=True)
        unscheduled_first = self.store.setting("unscheduled-first", True)
        if not group_future:
            if unscheduled_first:
                open_tasks.sort(key=lambda task: task["due"] is not None)
            return [("Overdue", overdue), ("Due Today", due_today), ("", open_tasks),
                    ("Completed", completed)]
        unscheduled = [task for task in open_tasks if not task["due"]]
        show_periods = self.store.setting("show-week-month-groups", True)
        if show_periods:
            if unscheduled_first:
                later = unscheduled + later
            else:
                later += unscheduled
            future = [("This week", this_week), ("This month", this_month), ("Later", later)]
        else:
            remaining = this_week + this_month + later
            if unscheduled_first:
                remaining = unscheduled + remaining
            else:
                remaining += unscheduled
            future = [("Later", remaining)]
        return [("Overdue", overdue), ("Due Today", due_today), *future,
                ("Completed", completed)]

    def populate_task_rows(self, rows, tasks, show_list_badge):
        for task in tasks:
            row = self.task_row(task, show_list_badge=show_list_badge)
            rows.append(row)
            if task["id"] == self.task_id and self.right.get_show_sidebar():
                row.add_css_class("cue-task-selected")

    @staticmethod
    def timeline_heading(heading, enabled):
        if not enabled:
            return heading
        heading.set_hexpand(True)
        heading.set_margin_start(0)
        return heading

    def completed_heading(self, rows, tasks, show_list_badge):
        content = box(spacing=8, baseline_position=Gtk.BaselinePosition.CENTER)
        content.append(label("Completed", "heading", valign=Gtk.Align.BASELINE))
        count = label(str(len(tasks)), "caption", "dim-label", "cue-task-section-count",
                      valign=Gtk.Align.BASELINE)
        count.set_margin_top(1)
        content.append(count)
        arrow = Gtk.Image()
        content.append(arrow)
        content.append(Gtk.Box(hexpand=True))
        button = Gtk.Button(child=content)
        button.add_css_class("flat")
        button.add_css_class("cue-section-heading")
        button.add_css_class("cue-task-section-heading")
        button.update_property([Gtk.AccessibleProperty.LABEL], [f"Completed ({len(tasks)})"])

        def update():
            expanded = not self.completed_collapsed
            if expanded and rows.get_first_child() is None:
                self.populate_task_rows(rows, tasks, show_list_badge)
            rows.set_visible(expanded)
            arrow.set_from_icon_name("pan-down-symbolic" if expanded else "pan-end-symbolic")
            button.set_tooltip_text("Collapse Completed Tasks" if expanded else "Expand Completed Tasks")
            button.update_state([Gtk.AccessibleState.EXPANDED], [expanded])

        def toggle(_button):
            self.completed_collapsed = not self.completed_collapsed
            self.store.set_setting("completed-collapsed", self.completed_collapsed)
            update()

        button.connect("clicked", toggle)
        update()
        return button

    def collapsible_task_heading(self, heading, rows, tasks, show_list_badge):
        content = box(spacing=8, baseline_position=Gtk.BaselinePosition.CENTER)
        content.append(label(heading, "heading", valign=Gtk.Align.BASELINE))
        count = label(str(len(tasks)), "caption", "dim-label", "cue-task-section-count",
                      valign=Gtk.Align.BASELINE)
        count.set_margin_top(1)
        content.append(count)
        arrow = Gtk.Image()
        content.append(arrow)
        content.append(Gtk.Box(hexpand=True))
        button = Gtk.Button(child=content)
        button.add_css_class("flat")
        button.add_css_class("cue-section-heading")
        button.add_css_class("cue-task-section-heading")
        button.update_property([Gtk.AccessibleProperty.LABEL], [f"{heading} ({len(tasks)})"])

        def update():
            expanded = heading not in self.collapsed_task_sections
            if expanded and rows.get_first_child() is None:
                self.populate_task_rows(rows, tasks, show_list_badge)
            rows.set_visible(expanded)
            arrow.set_from_icon_name("pan-down-symbolic" if expanded else "pan-end-symbolic")
            button.set_tooltip_text(f"Collapse {heading}" if expanded else f"Expand {heading}")
            button.update_state([Gtk.AccessibleState.EXPANDED], [expanded])

        def toggle(_button):
            self.collapsed_task_sections.symmetric_difference_update({heading})
            self.store.set_setting("collapsed-task-sections", sorted(self.collapsed_task_sections))
            update()

        button.connect("clicked", toggle)
        update()
        return button

    def task_row(self, task, *, nested=False, show_list_badge=False):
        row = Gtk.ListBoxRow()
        row.task_id = task["id"]
        row.add_css_class("cue-task-row")
        due = task["due"]
        today = date.today().isoformat()
        if not task["completed"] and due and due < today:
            row.add_css_class("cue-task-overdue")
        line = box(spacing=8)
        if nested:
            line.append(Gtk.Image(icon_name="list-drag-handle-symbolic", tooltip_text="Drag to reorder"))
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
        if not nested and (parent := self.tasks_by_id.get(task["parent_id"])):
            parts.append(" ".join(parent["title"].split()))
        children = self.children.get(task["id"])
        if children:
            checked = sum(child["completed"] for child in children)
            parts.append(f"{checked}/{len(children)} subtasks")
        reminder = local_time(task["reminder"]).strftime("%H:%M") if task["reminder"] else None
        if due == today and not task["completed"]:
            metadata = box()
            if parts:
                metadata.append(label(" · ".join(parts) + " · ", "caption", "dim-label",
                                      single_line_mode=True, ellipsize=Pango.EllipsizeMode.END))
            metadata.append(label("Today", "caption", "cue-task-due-today"))
            if reminder:
                metadata.append(label(" · " + reminder, "caption", "dim-label"))
            words.append(metadata)
        else:
            if due:
                parts.append(short_date(due))
            if reminder:
                parts.append(reminder)
            if parts:
                words.append(label(" · ".join(parts), "caption", "dim-label", single_line_mode=True,
                                   ellipsize=Pango.EllipsizeMode.END))
        line.append(words)
        if task["sync_error"]:
            line.append(Gtk.Image(icon_name="dialog-warning-symbolic", tooltip_text=task["sync_error"]))
        if task["recurrence"]:
            line.append(Gtk.Image(icon_name="media-playlist-repeat-symbolic", tooltip_text="Recurring task"))
        if not task["due"]:
            unscheduled = Gtk.Image(icon_name=UNSCHEDULED_ICON, tooltip_text="No due date")
            unscheduled.update_property([Gtk.AccessibleProperty.LABEL], ["No due date"])
            line.append(unscheduled)
        if priority := task["priority"]:
            tone = "high" if priority < 5 else "low" if priority > 5 else "medium"
            line.append(label(tone.title(), "caption", "cue-priority", f"cue-priority-{tone}",
                              valign=Gtk.Align.CENTER, tooltip_text=f"{tone.title()} priority"))
        if show_list_badge:
            if task["account_id"] is None:
                line.append(list_badge("Local", "cue-list-local"))
            line.append(list_badge(task["list_name"], f"cue-c{task['list_color']}"))
        line.append(Gtk.Image(icon_name="go-next-symbolic"))
        row.set_child(line)
        if nested:
            self.make_subtask_orderable(row, task["id"])
        return row

    def make_subtask_orderable(self, row, task_id):
        source = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
        source.connect("prepare", lambda *_: Gdk.ContentProvider.new_for_value(task_id))
        row.add_controller(source)

        target = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)

        def mark(y):
            after = y >= row.get_height() / 2
            row.remove_css_class("cue-subtask-drop-before" if after else "cue-subtask-drop-after")
            row.add_css_class("cue-subtask-drop-after" if after else "cue-subtask-drop-before")

        def enter(_target, _x, y):
            mark(y)
            return Gdk.DragAction.MOVE

        def motion(_target, _x, y):
            mark(y)
            return Gdk.DragAction.MOVE

        def leave(*_args):
            row.remove_css_class("cue-subtask-drop-before")
            row.remove_css_class("cue-subtask-drop-after")

        def drop(_target, moved_id, _x, y):
            leave()
            if moved_id == task_id:
                return False
            if not self.store.move_subtask(moved_id, task_id, after=y >= row.get_height() / 2):
                return False
            self.refresh()
            return True

        target.connect("enter", enter)
        target.connect("motion", motion)
        target.connect("leave", leave)
        target.connect("drop", drop)
        row.add_controller(target)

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
        self.flush_editor()
        task = self.store.task(task_id)
        if not task:
            self.toast("This task is no longer available")
            return
        self.task_id = task_id
        self.build_editor(task)
        self.right.set_show_sidebar(True)
        self.render_tasks()

    def toggle_task_details(self, _list, row):
        if self.task_id == row.task_id and self.right.get_show_sidebar():
            self.close_details()
        else:
            self.open_task(row.task_id)

    def close_details(self, *_):
        self.flush_editor()
        self.task_id = None
        self.subtask_rows = None
        self.editor_update = None
        self.editor_commits.clear()
        self.right.set_show_sidebar(False)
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
        group.append(label("Subtasks", "heading", "cue-section-heading"))
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        rows.add_css_class("boxed-list")
        rows.connect("row-activated", self.toggle_task_details)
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

    def date_row(self, title, value, changed):
        row = Adw.ActionRow(title=title)
        calendar_widget = Gtk.Calendar()
        button = Gtk.MenuButton(label=short_date(value) if value else "Choose", valign=Gtk.Align.CENTER)
        popover = Gtk.Popover()
        popover.set_child(calendar_widget)
        button.set_popover(popover)

        def display(stamp):
            nonlocal value
            value = stamp
            button.set_label(short_date(stamp) if stamp else "Choose")

        def show(*_args):
            day = date.fromisoformat(value) if value else date.today()
            with calendar_widget.handler_block(selection):
                calendar_widget.select_day(GLib.DateTime.new_local(day.year, day.month, day.day, 12, 0, 0))

        def date_selected(widget):
            stamp = widget.get_date().format("%F")
            popover.popdown()
            changed(stamp)

        def reselect_day(gesture, _count, x, y):
            # Gtk.Calendar only emits day-selected when its selection changes.
            cell = calendar_widget.pick(x, y, Gtk.PickFlags.DEFAULT)
            if (cell and cell.has_css_class("day-number")
                    and cell.get_state_flags() & Gtk.StateFlags.SELECTED):
                gesture.set_state(Gtk.EventSequenceState.CLAIMED)
                date_selected(calendar_widget)

        selection = calendar_widget.connect("day-selected", date_selected)
        popover.connect("show", show)
        click = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY, propagation_phase=Gtk.PropagationPhase.CAPTURE)
        click.connect("pressed", reselect_day)
        calendar_widget.add_controller(click)
        clear = icon_button("edit-clear-symbolic", f"Clear {title.lower()}", lambda *_: changed(None))
        clear.set_valign(Gtk.Align.CENTER)
        row.add_suffix(button)
        row.add_suffix(clear)
        return row, display

    def repeat_row(self, rule, due, changed):
        row = Adw.ActionRow(title="Repeat")
        button = Gtk.MenuButton(label=repeat_description(rule, due()), valign=Gtk.Align.CENTER, can_shrink=True)
        popover = Gtk.Popover()
        choices = margins(box(True, 2), 5)
        popover.set_child(choices)
        button.set_popover(popover)
        row.add_suffix(button)
        row.set_activatable_widget(button)

        def display(recurrence):
            nonlocal rule
            rule = recurrence
            button.set_label(repeat_description(rule, due()))

        def choose(recurrence):
            popover.popdown()
            changed(recurrence)

        for value, name in REPEAT_CHOICES:
            option = Gtk.Button(label=name)
            option.add_css_class("flat")
            option.get_child().set_xalign(0)
            option.connect("clicked", lambda _, recurrence=value: choose(recurrence))
            choices.append(option)
        choices.append(Gtk.Separator())
        custom = Gtk.Button(label="Custom…")
        custom.add_css_class("flat")
        custom.get_child().set_xalign(0)

        def open_custom(*_args):
            popover.popdown()
            self.custom_repeat(rule, due(), changed)

        custom.connect("clicked", open_custom)
        choices.append(custom)
        return row, display

    def custom_repeat(self, rule, due, apply):
        pattern = repeat_pattern(rule) or RepeatPattern("DAILY")
        anchor = date.fromisoformat(due) if due else date.today()
        dialog = Adw.AlertDialog(heading="Custom Repeat")
        fields = Adw.PreferencesGroup()
        interval = Adw.SpinRow.new(Gtk.Adjustment(value=pattern.interval, lower=1,
                                    upper=max(999, pattern.interval), step_increment=1, page_increment=10), 1, 0)
        interval.set_title("Repeat Every")
        fields.add(interval)
        frequency = Adw.ComboRow(title="Frequency", model=Gtk.StringList.new(["Days", "Weeks", "Months", "Years"]),
                                 selected=FREQUENCIES.index(pattern.frequency))
        fields.add(frequency)
        weekly = box(True, 8, margin_top=12)
        weekly.append(label("Days of the Week", "heading"))
        days = box(spacing=4, homogeneous=True)
        selected = pattern.weekdays or (DAY_CODES[anchor.weekday()],)
        toggles = {}
        for index, code in enumerate(DAY_CODES):
            toggle = Gtk.ToggleButton(label=calendar.day_abbr[index], active=code in selected,
                                      tooltip_text=calendar.day_name[index], hexpand=True)
            days.append(toggle)
            toggles[code] = toggle
        weekly.append(days)
        fields.add(weekly)
        dialog.set_extra_child(fields)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("apply", "Apply")
        dialog.set_close_response("cancel")
        dialog.set_default_response("apply")
        dialog.set_response_appearance("apply", Adw.ResponseAppearance.SUGGESTED)

        def update(*_args):
            is_weekly = FREQUENCIES[frequency.get_selected()] == "WEEKLY"
            weekly.set_visible(is_weekly)
            dialog.set_response_enabled("apply", not is_weekly or any(toggle.get_active() for toggle in toggles.values()))

        frequency.connect("notify::selected", update)
        for toggle in toggles.values():
            toggle.connect("toggled", update)
        update()

        def response(_dialog, result):
            if result == "apply":
                unit = FREQUENCIES[frequency.get_selected()]
                weekdays = tuple(code for code, toggle in toggles.items() if toggle.get_active()) if unit == "WEEKLY" else ()
                apply(RepeatPattern(unit, int(interval.get_value()), weekdays, pattern.week_start).rule())

        dialog.connect("response", response)
        dialog.present(self)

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
            row.emit("entry-activated")

        popover.connect("show", show)
        use.connect("clicked", apply)
        return row

    def flush_editor(self):
        for commit in tuple(self.editor_commits):
            commit()

    def watch_editor_text(self, widget, emitter, read, write, save):
        pending = 0

        def commit(*_args):
            nonlocal pending
            if pending:
                GLib.source_remove(pending)
                pending = 0
                save(read())

        def elapsed():
            nonlocal pending
            pending = 0
            save(read())
            return GLib.SOURCE_REMOVE

        def changed(*_args):
            nonlocal pending
            if pending:
                GLib.source_remove(pending)
            pending = GLib.timeout_add(450, elapsed)

        handler = emitter.connect("changed", changed)
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", commit)
        widget.add_controller(focus)
        if isinstance(widget, Adw.EntryRow):
            widget.connect("entry-activated", commit)
        self.editor_commits.append(commit)

        def display(value):
            if not pending and read() != value:
                with emitter.handler_block(handler):
                    write(value)

        return display

    @staticmethod
    def highlight_saved(widget):
        def fade():
            widget.saved_highlight = 0
            widget.remove_css_class("cue-field-saved")
            return GLib.SOURCE_REMOVE

        if previous := getattr(widget, "saved_highlight", 0):
            GLib.source_remove(previous)
        widget.add_css_class("cue-editor-field")
        widget.add_css_class("cue-field-saved")
        widget.saved_highlight = GLib.timeout_add(350, fade)

    def build_editor(self, task):
        empty(self.editor)
        self.editor_commits.clear()
        self.subtask_rows = None
        task_id = task["id"]
        current = task
        updating = False
        displays = {}

        def update(latest, force=()):
            nonlocal current, updating
            changed = {key for key in displays if current[key] != latest[key]}
            changed.update(force)
            if "due" in changed:
                changed.add("recurrence")
            current = latest
            updating = True
            try:
                for key, display in displays.items():
                    if key in changed:
                        display(latest[key])
            finally:
                updating = False

        def apply(widget, field, value):
            if updating or self.task_id != task_id or current[field] == value:
                return
            if self.app.change_task(task_id, {field: value}):
                self.highlight_saved(widget)
            if self.task_id == task_id:
                # Recurring tasks can advance their due date and remain open.
                update(current, force=(field,))

        microsoft_step = task["account_kind"] == "microsoft" and (task["parent_id"] or task["parent_uid"])
        if parent := self.tasks_by_id.get(task["parent_id"]):
            back = Gtk.Button(label=f"Parent: {parent['title']}", halign=Gtk.Align.FILL)
            back.add_css_class("flat")
            back.get_child().set_ellipsize(Pango.EllipsizeMode.END)
            back.connect("clicked", lambda *_: self.open_task(parent["id"]))
            self.editor.append(back)
        identity = Adw.PreferencesGroup()
        title = Adw.EntryRow(title="Title", text=task["title"])

        def save_title(value):
            if value:
                title.remove_css_class("error")
                title.set_tooltip_text(None)
                apply(title, "title", value)
            else:
                title.add_css_class("error")
                title.set_tooltip_text("Enter a task title")

        displays["title"] = self.watch_editor_text(title, title, lambda: title.get_text().strip(),
                                                    title.set_text, save_title)
        identity.add(title)
        self.editor.append(identity)
        fields = Adw.PreferencesGroup()
        current_list = self.lists_by_id.get(task["list_id"])
        if not task["parent_id"] and not task["parent_uid"]:
            source_account = task["account_id"]
            destinations = [item for item in self.lists if (
                item["account_id"] is None or source_account is None or item["account_id"] == source_account
            )]
            accounts = {item["id"]: item["name"] for item in self.store.accounts()}

            def destination_name(item):
                group = accounts.get(item["account_id"], "On This Device")
                return f"{group} · {item['name']}"

            destination_ids = [item["id"] for item in destinations]
            location = Adw.ComboRow(title="Category",
                                    model=Gtk.StringList.new([destination_name(item) for item in destinations]))

            def show_location(list_id):
                if list_id in destination_ids:
                    location.set_selected(destination_ids.index(list_id))

            show_location(task["list_id"])
            displays["list_id"] = show_location

            def move_location(row, _prop):
                if updating or self.task_id != task_id:
                    return
                selected = row.get_selected()
                if selected >= len(destination_ids):
                    return
                target = destination_ids[selected]
                if target == current["list_id"]:
                    return
                if self.app.move_task(task_id, target):
                    self.highlight_saved(row)
                else:
                    show_location(current["list_id"])

            location.connect("notify::selected", move_location)
            fields.add(location)
        else:
            location = Adw.ActionRow(title="Category",
                                     subtitle=current_list["name"] if current_list else task["list_name"])
            location.set_tooltip_text("Move the parent task to change this subtask’s list")
            fields.add(location)
        completed = Adw.SwitchRow(title="Completed", active=bool(task["completed"]))
        displays["completed"] = lambda value: completed.set_active(bool(value))
        completed.connect("notify::active", lambda row, _: apply(row, "completed", int(row.get_active())))
        fields.add(completed)
        if not microsoft_step:
            due_row, displays["due"] = self.date_row("Due date", task["due"],
                                                     lambda stamp: apply(due_row, "due", stamp))
            fields.add(due_row)
            repeat_field, displays["recurrence"] = self.repeat_row(
                task["recurrence"], lambda: current["due"],
                lambda rule: apply(repeat_field, "recurrence", rule),
            )
            fields.add(repeat_field)
            reminder_time = local_time(task["reminder"]) if task["reminder"] else None

            def save_reminder(widget, day):
                value = None
                if day:
                    old = local_time(current["reminder"]) if current["reminder"] else None
                    entered = time.get_text().strip()
                    try:
                        if len(entered) not in (4, 5) or entered[-3] != ":":
                            raise ValueError
                        wall_time = datetime.strptime(f"{day} {entered}", "%Y-%m-%d %H:%M")
                    except ValueError:
                        time.add_css_class("error")
                        time.set_tooltip_text("Enter a reminder time in HH:MM format")
                        if widget is reminder_row:
                            self.toast("Enter a reminder time in HH:MM format")
                        return
                    if old and old.replace(tzinfo=None, second=0, microsecond=0) == wall_time:
                        value = current["reminder"]
                    else:
                        value = wall_time.astimezone(timezone.utc).isoformat(timespec="seconds")
                time.remove_css_class("error")
                time.set_tooltip_text(None)
                apply(widget, "reminder", value)

            reminder_row, show_reminder_date = self.date_row(
                "Reminder date", reminder_time.date().isoformat() if reminder_time else None,
                lambda day: save_reminder(reminder_row, day),
            )
            fields.add(reminder_row)

            def save_time(*_args):
                if current["reminder"]:
                    save_reminder(time, local_time(current["reminder"]).date().isoformat())

            time = self.time_row(reminder_time)
            show_time = self.watch_editor_text(time, time, lambda: time.get_text().strip(),
                                               time.set_text, save_time)

            def show_reminder(stamp):
                value = local_time(stamp) if stamp else None
                show_reminder_date(value.date().isoformat() if value else None)
                show_time(value.strftime("%H:%M") if value else "09:00")

            displays["reminder"] = show_reminder
            fields.add(time)
            value = task["priority"]
            choices = [0, 1, 5, 9]
            names = Gtk.StringList.new(["None", "High", "Medium", "Low"])
            priority = Adw.ComboRow(title="Priority", model=names)

            def show_priority(level):
                if level not in choices:
                    choices.append(level)
                    names.append(f"Priority {level}")
                priority.set_selected(choices.index(level))

            show_priority(value)
            displays["priority"] = show_priority
            priority.connect("notify::selected", lambda row, _: apply(row, "priority", choices[row.get_selected()]))
            fields.add(priority)
        self.editor.append(fields)
        if not microsoft_step:
            self.editor.append(self.subtask_section(task["id"]))
            self.editor.append(label("Notes", "heading", "cue-section-heading"))
            notes = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=8, bottom_margin=8,
                                 left_margin=8, right_margin=8)
            notes.get_buffer().set_text(task["notes"])
            notes.update_property([Gtk.AccessibleProperty.LABEL], ["Notes"])
            notes_frame = Gtk.Frame(child=notes)
            notes_frame.set_size_request(-1, 95)
            self.editor.append(notes_frame)
            buffer = notes.get_buffer()
            displays["notes"] = self.watch_editor_text(
                notes, buffer, lambda: buffer.get_text(*buffer.get_bounds(), False),
                buffer.set_text, lambda value: apply(notes_frame, "notes", value),
            )
        error = label("", "error", wrap=True)

        def show_error(message):
            error.set_label(message or "")
            error.set_visible(bool(message))

        show_error(task["sync_error"])
        displays["sync_error"] = show_error
        self.editor.append(error)
        remove = Gtk.Button(label="Delete", halign=Gtk.Align.START)
        remove.add_css_class("destructive-action")
        remove.connect("clicked", lambda *_: self.app.confirm_delete(task_id, current["title"]))
        self.editor.append(remove)
        self.editor_update = update
