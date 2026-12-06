import calendar
from dataclasses import dataclass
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
FREQUENCIES = ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")
GRAPH_FREQUENCIES = dict(zip(FREQUENCIES, ("daily", "weekly", "absoluteMonthly", "absoluteYearly")))


class RepeatError(ValueError):
    pass


@dataclass(frozen=True)
class RepeatPattern:
    frequency: str
    interval: int = 1
    weekdays: tuple[str, ...] = ()
    week_start: str = "MO"

    def rule(self):
        parts = ["FREQ=" + self.frequency]
        if self.interval != 1:
            parts.append(f"INTERVAL={self.interval}")
        if self.weekdays:
            parts.append("BYDAY=" + ",".join(self.weekdays))
        if self.frequency == "WEEKLY" and self.week_start != "MO":
            parts.append("WKST=" + self.week_start)
        return ";".join(parts)


def repeat_pattern(rule):
    if not rule:
        return None
    try:
        parts = dict(part.split("=", 1) for part in rule.upper().split(";"))
        frequency = parts.pop("FREQ", "")
        interval = int(parts.pop("INTERVAL", "1"))
        days = set(parts.pop("BYDAY").split(",")) if frequency == "WEEKLY" and "BYDAY" in parts else set()
        week_start = parts.pop("WKST", "MO") if frequency == "WEEKLY" else "MO"
    except ValueError:
        return None
    if parts or frequency not in FREQUENCIES or interval < 1 or days.difference(DAY_CODES) or week_start not in DAY_CODES:
        return None
    return RepeatPattern(frequency, interval, tuple(day for day in DAY_CODES if day in days), week_start)


def repeat_preset(rule, due):
    if not rule:
        return None
    pattern = repeat_pattern(rule)
    if not pattern or pattern.interval != 1:
        return ""
    if pattern.weekdays:
        if pattern.weekdays == DAY_CODES[:5]:
            return WEEKDAYS
        if due and pattern.weekdays == (DAY_CODES[date.fromisoformat(due).weekday()],):
            return "FREQ=WEEKLY"
        return ""
    return "FREQ=" + pattern.frequency


def repeat_description(rule, due):
    preset = repeat_preset(rule, due)
    if preset != "":
        return dict(REPEAT_CHOICES)[preset]
    if not (pattern := repeat_pattern(rule)):
        return "Custom"
    unit = dict(zip(FREQUENCIES, ("day", "week", "month", "year")))[pattern.frequency]
    description = f"Every {unit}" if pattern.interval == 1 else f"Every {pattern.interval} {unit}s"
    if pattern.weekdays:
        days = ", ".join(calendar.day_abbr[DAY_CODES.index(day)] for day in pattern.weekdays)
        description += f" · {days}"
    return description


def repeat_due(rule, due):
    day = date.fromisoformat(due) if due else date.today()
    if (pattern := repeat_pattern(rule)) and pattern.weekdays:
        days = min((DAY_CODES.index(weekday) - day.weekday()) % 7 for weekday in pattern.weekdays)
        day += timedelta(days=days)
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
    repeat = repeat_pattern(rule)
    if not repeat or not due:
        raise RepeatError("Choose a supported Microsoft To Do repeat pattern and due date.")
    day = date.fromisoformat(due)
    pattern = {"type": GRAPH_FREQUENCIES[repeat.frequency], "interval": repeat.interval}
    if pattern["type"] == "weekly":
        days = repeat.weekdays or (DAY_CODES[day.weekday()],)
        pattern.update(daysOfWeek=[GRAPH_DAYS[DAY_CODES.index(weekday)] for weekday in days],
                       firstDayOfWeek=GRAPH_DAYS[DAY_CODES.index(repeat.week_start)])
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
    if not due or not isinstance(repeat_range, dict) or repeat_range.get("type") != "noEnd" or not isinstance(pattern, dict):
        return GRAPH_CUSTOM
    frequency = next((name for name, kind in GRAPH_FREQUENCIES.items() if kind == pattern.get("type")), None)
    interval = pattern.get("interval")
    if not frequency or not isinstance(interval, int) or interval < 1:
        return GRAPH_CUSTOM
    day = date.fromisoformat(due)
    if frequency in ("MONTHLY", "YEARLY") and pattern.get("dayOfMonth") != day.day:
        return GRAPH_CUSTOM
    if frequency == "YEARLY" and pattern.get("month") != day.month:
        return GRAPH_CUSTOM
    if frequency != "WEEKLY":
        return RepeatPattern(frequency, interval).rule()
    days = pattern.get("daysOfWeek")
    week_start = pattern.get("firstDayOfWeek", "monday")
    if not isinstance(days, list) or not days or any(value not in GRAPH_DAYS for value in days) or week_start not in GRAPH_DAYS:
        return GRAPH_CUSTOM
    weekdays = tuple(code for code, name in zip(DAY_CODES, GRAPH_DAYS) if name in days)
    start = DAY_CODES[GRAPH_DAYS.index(week_start)] if interval > 1 else "MO"
    if interval == 1 and weekdays == (DAY_CODES[day.weekday()],):
        weekdays = ()
    return RepeatPattern(frequency, interval, weekdays, start).rule()
