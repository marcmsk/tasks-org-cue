from datetime import date, datetime, time, timedelta, timezone

from dateutil.rrule import rrulestr


WEEKDAYS = "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"
REPEAT_CHOICES = (
    (None, "Does Not Repeat"),
    ("FREQ=DAILY", "Daily"),
    (WEEKDAYS, "Weekdays"),
    ("FREQ=WEEKLY", "Weekly"),
    ("FREQ=MONTHLY", "Monthly"),
    ("FREQ=YEARLY", "Yearly"),
)
GRAPH_CUSTOM = "microsoft-custom"
DAY_CODES = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
GRAPH_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class RepeatError(ValueError):
    pass


def repeat_preset(rule, due):
    if not rule:
        return None
    parts = dict(part.split("=", 1) for part in rule.upper().split(";") if "=" in part)
    if parts.get("INTERVAL") == "1":
        del parts["INTERVAL"]
    if set(parts) == {"FREQ", "BYDAY"} and parts["FREQ"] == "WEEKLY":
        days = set(parts["BYDAY"].split(","))
        if days == set(DAY_CODES[:5]):
            return WEEKDAYS
        if due and days == {DAY_CODES[date.fromisoformat(due).weekday()]}:
            return "FREQ=WEEKLY"
    if set(parts) == {"FREQ"} and (rule := "FREQ=" + parts["FREQ"]) in dict(REPEAT_CHOICES):
        return rule
    return ""


def repeat_due(rule, due):
    day = date.fromisoformat(due) if due else date.today()
    if rule == WEEKDAYS and day.weekday() >= 5:
        day += timedelta(days=7 - day.weekday())
    return day.isoformat()


def next_occurrence(rule, due, start=None, *, today=None):
    """Advance a date-based series and retain the remaining count for finite rules."""
    try:
        parts = dict(part.split("=", 1) for part in rule.upper().split(";"))
        if (parts.get("FREQ") not in ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")
                or set(parts).intersection(("BYHOUR", "BYMINUTE", "BYSECOND"))
                or int(parts.get("INTERVAL", "1")) < 1
                or ("COUNT" in parts and int(parts["COUNT"]) < 1)):
            raise ValueError
        due_date = date.fromisoformat(due)
        anchor = start or due_date
        offset = due_date - anchor
        start_at = datetime.combine(anchor, time.min)
        cutoff = datetime.combine(max(due_date, today or date.today()) - offset, time.max)
        until = parts.get("UNTIL")
        if until:
            parts["UNTIL"] = until.rstrip("Z")
        schedule = rrulestr(";".join(f"{key}={value}" for key, value in parts.items()), dtstart=start_at)
        next_start = schedule.after(cutoff)
        if next_start is None:
            return None, None
        if "COUNT" in parts:
            consumed = len(schedule.between(start_at, next_start, inc=True)) - 1
            parts["COUNT"] = str(int(parts["COUNT"]) - consumed)
            if until:
                parts["UNTIL"] = until
            rule = ";".join(f"{key}={value}" for key, value in parts.items())
        return (next_start.date() + offset).isoformat(), rule
    except (TypeError, ValueError, OverflowError) as error:
        raise RepeatError("This repeat pattern can be completed in its source app.") from error


def shift_reminder(stamp, days):
    if stamp is None:
        return None
    wall = datetime.fromisoformat(stamp).astimezone().replace(tzinfo=None)
    return (wall + timedelta(days=days)).astimezone(timezone.utc).isoformat(timespec="seconds")


def graph_repeat(rule, due):
    if rule is None:
        return None
    if rule not in dict(REPEAT_CHOICES) or not due:
        raise RepeatError("Choose a supported Microsoft To Do repeat pattern and due date.")
    day = date.fromisoformat(due)
    pattern = {"type": {"FREQ=DAILY": "daily", WEEKDAYS: "weekly", "FREQ=WEEKLY": "weekly",
                        "FREQ=MONTHLY": "absoluteMonthly", "FREQ=YEARLY": "absoluteYearly"}[rule], "interval": 1}
    if pattern["type"] == "weekly":
        pattern.update(daysOfWeek=list(GRAPH_DAYS[:5]) if rule == WEEKDAYS else [GRAPH_DAYS[day.weekday()]],
                       firstDayOfWeek="monday")
    if pattern["type"] in ("absoluteMonthly", "absoluteYearly"):
        pattern["dayOfMonth"] = day.day
    if pattern["type"] == "absoluteYearly":
        pattern["month"] = day.month
    return {"pattern": pattern, "range": {"type": "noEnd", "startDate": due}}


def graph_repeat_rule(recurrence, due):
    if not isinstance(recurrence, dict) or not recurrence:
        return None
    repeat_range = recurrence.get("range")
    pattern = recurrence.get("pattern")
    if due and isinstance(repeat_range, dict) and repeat_range.get("type") == "noEnd" and isinstance(pattern, dict):
        for rule, _name in REPEAT_CHOICES[1:]:
            expected = graph_repeat(rule, due)["pattern"]
            days = expected.pop("daysOfWeek", ())
            expected.pop("firstDayOfWeek", None)
            if all(pattern.get(key) == value for key, value in expected.items()):
                if not days or set(pattern.get("daysOfWeek") or ()) == set(days):
                    return rule
    return GRAPH_CUSTOM
