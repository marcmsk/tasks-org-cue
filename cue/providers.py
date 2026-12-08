import base64
import hashlib
import json
import re
import secrets
from datetime import date, datetime, time, timedelta, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .recurrence import GRAPH_CUSTOM, RepeatError, graph_repeat, graph_repeat_rule
from .sync_log import LOG


DAV = "{DAV:}"
CAL = "{urn:ietf:params:xml:ns:caldav}"
GRAPH = "https://graph.microsoft.com/v1.0/"
MICROSOFT = "https://login.microsoftonline.com/common/oauth2/v2.0/"
SCOPE = "offline_access https://graph.microsoft.com/Tasks.ReadWrite"
LIMIT = 16 * 1024 * 1024


class SyncError(Exception):
    pass


class MicrosoftDeleteConflict(SyncError):
    def __init__(self, remote_version):
        self.remote_version = remote_version or ""
        super().__init__("A task changed in Microsoft To Do before deletion. Review it in Sync Status.")


class SyncStopped(Exception):
    pass


def check_sync_cancelled(cancelled):
    if cancelled is not None and cancelled.is_set():
        raise SyncStopped


class ResponseError(SyncError):
    def __init__(self, status, headers):
        self.status = status
        self.headers = headers
        messages = {401: "Sign-in required. Check the account credentials.",
                    403: "This account cannot make that change.",
                    412: "The server copy changed. The local edit was kept.",
                    429: "The server is limiting requests. Try again later."}
        super().__init__(messages.get(status, f"The server returned HTTP {status}."))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request(method, url, headers=None, body=None):
    try:
        with build_opener(NoRedirect()).open(Request(url, data=body, headers=headers or {}, method=method),
                                             timeout=15) as result:
            LOG.debug("HTTP %s returned %d", method, result.status)
            data = result.read(LIMIT + 1)
            if len(data) > LIMIT:
                raise SyncError("The server response exceeded the size limit.")
            return data, result.headers
    except HTTPError as error:
        LOG.debug("HTTP %s returned %d", method, error.code)
        raise ResponseError(error.code, error.headers) from None
    except (URLError, TimeoutError, OSError):
        raise SyncError("Could not reach the server. Check your connection and account URL.") from None


def origin(url):
    parts = urlsplit(url)
    if (parts.scheme not in ("https", "http") or not parts.hostname
            or parts.username is not None or parts.password is not None or parts.fragment):
        raise SyncError("Enter a valid server URL.")
    if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise SyncError("Use HTTPS for CalDAV accounts.")
    try:
        return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise SyncError("Enter a valid server port.") from None


def parse_xml(data):
    if re.search(br"<!\s*(doctype|entity)\b", data, re.IGNORECASE):
        raise SyncError("The server returned unsupported XML.")
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise SyncError("The server returned invalid CalDAV data.") from None
    if root.tag != DAV + "multistatus":
        raise SyncError("The server did not return a CalDAV multi-status response.")
    return root


def property_rows(data):
    for row in parse_xml(data).findall(DAV + "response"):
        href = row.findtext(DAV + "href")
        props = {}
        for item in row.findall(DAV + "propstat"):
            status = item.findtext(DAV + "status", "").split()
            values = item.find(DAV + "prop")
            if len(status) > 1 and status[1] == "200" and values is not None:
                props.update((value.tag, value) for value in values)
        if href:
            yield href, props


def clean_text(value):
    return re.sub(r"\\([nN,;\\])", lambda m: "\n" if m[1].lower() == "n" else m[1], value)


def quote_text(value):
    return value.replace("\\", "\\\\").replace("\r\n", "\n").replace("\r", "\n").replace(
        "\n", "\\n").replace(";", "\\;").replace(",", "\\,")


def calendar_lines(raw):
    return re.sub(r"\r?\n[ \t]", "", raw).splitlines()


def fold(line):
    result = []
    current = ""
    width = 0
    for char in line:
        size = len(char.encode("utf-8"))
        if width + size > 75:
            result.append(current)
            current, width = " ", 1
        current += char
        width += size
    return "\r\n".join([*result, current])


def split_property(line):
    parts = re.match(r'^((?:"[^"]*"|[^":])+):(.*)$', line)
    if not parts:
        return "", "", ""
    key, _, attributes = parts[1].partition(";")
    return key.upper(), attributes, parts[2]


def calendar_time(value, attrs=""):
    try:
        parsed = datetime.strptime(value.rstrip("Z"), "%Y%m%dT%H%M%S")
        tzid = re.search(r'(?:^|;)TZID="?([^";]+)', attrs, re.IGNORECASE)
        if value.endswith("Z"):
            parsed = parsed.replace(tzinfo=timezone.utc)
        elif tzid:
            parsed = parsed.replace(tzinfo=ZoneInfo(tzid[1]))
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (ValueError, ZoneInfoNotFoundError):
        return None


def utc_stamp(value=None):
    date = datetime.fromisoformat(value) if value else datetime.now(timezone.utc)
    return date.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def task_slice(lines):
    starts = [i for i, line in enumerate(lines) if line.upper() == "BEGIN:VTODO"]
    if not starts:
        raise SyncError("A CalDAV resource did not contain a task.")
    start = starts[0]
    try:
        end = next(i for i in range(start + 1, len(lines)) if lines[i].upper() == "END:VTODO")
    except StopIteration:
        raise SyncError("The CalDAV task was incomplete.") from None
    return start, end, len(starts)


def task_properties(lines):
    start, end, _ = task_slice(lines)
    props, alarms = {}, []
    alarm = None
    for line in lines[start + 1:end]:
        name, attrs, value = split_property(line)
        if name == "BEGIN" and value.upper() == "VALARM":
            alarm = {}
        elif name == "END" and value.upper() == "VALARM":
            if alarm is not None:
                alarms.append(alarm)
            alarm = None
        elif name:
            (props if alarm is None else alarm)[name] = (attrs, value)
    return props, alarms


def parent_relation(lines):
    start, end, _ = task_slice(lines)
    depth = 0
    for line in lines[start + 1:end]:
        name, attrs, value = split_property(line)
        if name == "BEGIN":
            depth += 1
        elif name == "END":
            depth -= 1
        elif depth == 0 and name == "RELATED-TO":
            relation = re.search(r'(?:^|;)RELTYPE="?([^";]+)', attrs, re.IGNORECASE)
            if not relation or relation[1].upper() == "PARENT":
                return clean_text(value) or None
    return None


def alarm_time(alarms, props):
    for alarm in alarms:
        attrs, trigger = alarm.get("TRIGGER", ("", ""))
        if "VALUE=DATE-TIME" in attrs.upper():
            return calendar_time(trigger, attrs)
        duration = re.fullmatch(r"(-?)P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?",
                                trigger)
        if duration and any(duration.groups()[1:]):
            related_end = "RELATED=END" in attrs.upper()
            attr, date = props.get("DUE" if related_end else "DTSTART", ("", ""))
            base = calendar_time(date, attr)
            if not base and re.fullmatch(r"\d{8}", date):
                base = datetime.strptime(date, "%Y%m%d").astimezone(timezone.utc).isoformat()
            if base:
                days, hours, minutes, seconds = (int(item or 0) for item in duration.groups()[2:])
                offset = timedelta(weeks=int(duration[2] or 0), days=days, hours=hours,
                                   minutes=minutes, seconds=seconds)
                return (datetime.fromisoformat(base) + (-offset if duration[1] else offset)).isoformat(
                    timespec="seconds")
    return None


def calendar_date(attrs, value):
    if not re.match(r"^\d{8}", value):
        return None
    if stamp := calendar_time(value, attrs):
        return datetime.fromisoformat(stamp).astimezone().date()
    try:
        return datetime.strptime(value[:8], "%Y%m%d").date()
    except ValueError:
        return None


def caldav_repeat_start(raw, due):
    if not raw:
        return None
    lines = calendar_lines(raw)
    props, _ = task_properties(lines)
    if task_slice(lines)[2] > 1 or set(props).intersection(("EXDATE", "RDATE", "RECURRENCE-ID", "EXRULE", "DURATION")):
        raise RepeatError("Open this task in its source app to change or complete the repeat series.")
    old_start = calendar_date(*props.get("DTSTART", ("", "")))
    old_due = calendar_date(*props.get("DUE", ("", "")))
    if old_start and old_due and due:
        return date.fromisoformat(due) + (old_start - old_due)
    return None


def shifted_calendar_property(key, prop, days, default):
    attrs, value = prop
    if re.match(r"^\d{8}", value):
        stamp = datetime.strptime(value[:8], "%Y%m%d").date() + timedelta(days=days)
        return f"{key}{';' + attrs if attrs else ''}:{stamp:%Y%m%d}{value[8:]}"
    return f"{key};VALUE=DATE:{default.replace('-', '')}"


def parse_ical(raw, href, version):
    lines = calendar_lines(raw)
    props, alarms = task_properties(lines)
    value = lambda key: props.get(key, ("", ""))[1]
    recurrence = value("RRULE") or None
    due = calendar_date(*props.get("DUE", ("", "")))
    if not due and recurrence:
        due = calendar_date(*props.get("DTSTART", ("", "")))
    priority = value("PRIORITY")
    return dict(remote_id=href, remote_version=version, raw=raw, title=clean_text(value("SUMMARY")) or "Untitled task",
                notes=clean_text(value("DESCRIPTION")), due=due.isoformat() if due else None,
                reminder=alarm_time(alarms, props), recurrence=recurrence,
                priority=int(priority) if priority.isdigit() and int(priority) in range(10) else 0,
                completed=int(value("STATUS").upper() == "COMPLETED" or bool(value("COMPLETED"))),
                completed_at=calendar_time(value("COMPLETED")), relation_uid=clean_text(value("UID")) or None,
                parent_uid=parent_relation(lines))


def render_ical(task):
    raw = task["raw"]
    baseline = parse_ical(raw, "", "") if raw else {}
    lines = calendar_lines(raw) if raw else [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Cue//Tasks//EN", "BEGIN:VTODO",
        "UID:" + task["id"] + "@cue", "END:VTODO", "END:VCALENDAR",
    ]
    start, end, count = task_slice(lines)
    if count > 1:
        raise SyncError("This recurring task has exceptions and can only be viewed in Cue.")
    replacements = {"DTSTAMP": "DTSTAMP:" + utc_stamp(), "LAST-MODIFIED": "LAST-MODIFIED:" + utc_stamp()}
    if not raw and task.get("parent_uid"):
        replacements["RELATED-TO"] = "RELATED-TO;RELTYPE=PARENT:" + quote_text(task["parent_uid"])
    if task["title"] != baseline.get("title"):
        replacements["SUMMARY"] = "SUMMARY:" + quote_text(task["title"])
    if task["notes"] != baseline.get("notes"):
        replacements["DESCRIPTION"] = "DESCRIPTION:" + quote_text(task["notes"])
    recurrence = task.get("recurrence")
    due_changed = task["due"] != baseline.get("due")
    repeat_changed = recurrence != baseline.get("recurrence")
    replace_alarm = task["reminder"] != baseline.get("reminder")
    if repeat_changed:
        replacements["RRULE"] = "RRULE:" + recurrence if recurrence else None
    if recurrence and task["due"] and (due_changed or repeat_changed):
        props, alarms = task_properties(lines)
        old_due = baseline.get("due")
        days = (date.fromisoformat(task["due"]) - date.fromisoformat(old_due)).days if old_due else 0
        due_property = props.get("DUE", ("", ""))
        start_property = props.get("DTSTART", due_property)
        replacements["DUE"] = shifted_calendar_property("DUE", due_property if due_property[1] else start_property,
                                                         days, task["due"])
        replacements["DTSTART"] = shifted_calendar_property("DTSTART", start_property, days, task["due"])
        for key in ("DUE", "DTSTART"):
            props[key] = split_property(replacements[key])[1:]
        if alarms and task["reminder"] and alarm_time(alarms, props) == task["reminder"]:
            replace_alarm = False
    elif due_changed:
        replacements["DUE"] = "DUE;VALUE=DATE:" + task["due"].replace("-", "") if task["due"] else None
    if task["priority"] != baseline.get("priority"):
        replacements["PRIORITY"] = f"PRIORITY:{task['priority']}"
    if task["completed"] != baseline.get("completed"):
        replacements["STATUS"] = "STATUS:COMPLETED" if task["completed"] else "STATUS:NEEDS-ACTION"
        replacements["COMPLETED"] = "COMPLETED:" + utc_stamp(task["completed_at"]) if task["completed"] else None
        replacements["PERCENT-COMPLETE"] = "PERCENT-COMPLETE:100" if task["completed"] else "PERCENT-COMPLETE:0"
    kept = []
    in_alarm = False
    for line in lines[start + 1:end]:
        key, _, value = split_property(line)
        if key == "BEGIN" and value.upper() == "VALARM":
            in_alarm = True
        if (in_alarm and not replace_alarm) or (not in_alarm and key not in replacements):
            kept.append(line)
        if key == "END" and value.upper() == "VALARM":
            in_alarm = False
    kept.extend(value for value in replacements.values() if value is not None)
    if replace_alarm and task["reminder"]:
        kept.extend(["BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:" + quote_text(task["title"]),
                     "TRIGGER;VALUE=DATE-TIME:" + utc_stamp(task["reminder"]), "END:VALARM"])
    return "\r\n".join(map(fold, [*lines[:start + 1], *kept, *lines[end:], ""]))


class CalDAV:
    def __init__(self, endpoint, username, password):
        self.endpoint = endpoint
        self.origin = origin(endpoint)
        self.cancelled = None
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
        self.headers = {"Authorization": f"Basic {credentials}"}

    def url(self, href, base=None):
        url = urljoin(base or self.endpoint, href)
        if self.origin != origin(url):
            raise SyncError("The CalDAV server redirected to a different origin. Enter its final URL.")
        return url

    def fetch(self, method, url, body=None, headers=None, *, cancellable=True):
        for _attempt in range(4):
            if cancellable:
                check_sync_cancelled(self.cancelled)
            try:
                return request(method, self.url(url), self.headers | (headers or {}), body)
            except ResponseError as error:
                if error.status not in (301, 302, 307, 308) or method not in ("PROPFIND", "REPORT", "GET"):
                    raise
                location = error.headers.get("Location")
                if not location:
                    raise
                url = self.url(location, url)
        raise SyncError("The CalDAV server redirected too many times.")

    def propfind(self, url, properties, depth=0):
        body = f'<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop>{properties}</d:prop></d:propfind>'
        data, _ = self.fetch("PROPFIND", url, body.encode(),
                             {"Content-Type": "application/xml; charset=utf-8", "Depth": str(depth)})
        return list(property_rows(data))

    def calendar_home(self):
        base = self.endpoint
        try:
            rows = self.propfind(base, "<d:current-user-principal/><c:calendar-home-set/>")
        except ResponseError as error:
            if error.status not in (404, 405):
                raise
            base = self.url("/.well-known/caldav")
            rows = self.propfind(base, "<d:current-user-principal/><c:calendar-home-set/>")
            if rows:
                base = self.url(rows[0][0], base)
        anchor = rows[0][1] if rows else {}
        principal = anchor.get(DAV + "current-user-principal")
        home = anchor.get(CAL + "calendar-home-set")
        if home is None and principal is not None:
            href = principal.findtext(DAV + "href")
            if href:
                principal_url = self.url(href, base)
                home_rows = self.propfind(principal_url, "<c:calendar-home-set/>")
                home = home_rows[0][1].get(CAL + "calendar-home-set") if home_rows else None
                if home is not None:
                    base = principal_url
        if home is not None and home.findtext(DAV + "href"):
            base = self.url(home.findtext(DAV + "href"), base)
        return base

    def lists(self):
        base = self.calendar_home()
        result = []
        for href, props in self.propfind(base, "<d:displayname/><d:resourcetype/><c:supported-calendar-component-set/>", 1):
            kind = props.get(DAV + "resourcetype")
            components = props.get(CAL + "supported-calendar-component-set")
            if kind is None or kind.find(CAL + "calendar") is None:
                continue
            if components is not None and not any(item.get("name", "").upper() == "VTODO" for item in components):
                continue
            label = props.get(DAV + "displayname")
            result.append((self.url(href, base), (label.text if label is not None else None) or "Tasks"))
        if not result:
            raise SyncError("No task lists were found. Check that the account has a VTODO calendar.")
        return result

    def create_list(self, name):
        home = urlsplit(self.calendar_home())
        path = home.path.rstrip("/") + "/" + secrets.token_hex(16) + "/"
        href = self.url(home._replace(path=path).geturl())
        body = f'''<c:mkcalendar xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
            <d:set><d:prop><d:displayname>{escape(name)}</d:displayname>
            <c:supported-calendar-component-set><c:comp name="VTODO"/></c:supported-calendar-component-set>
            </d:prop></d:set></c:mkcalendar>'''
        try:
            self.fetch("MKCALENDAR", href, body.encode(), {"Content-Type": "application/xml; charset=utf-8"})
        except ResponseError as error:
            if error.status in (403, 405, 501):
                raise SyncError("This CalDAV server does not allow Cue to create task lists.") from None
            raise
        return href, name

    def delete_list(self, list_url):
        target = self.url(list_url)
        try:
            rows = self.propfind(target, "<d:resourcetype/><c:supported-calendar-component-set/>")
            if len(rows) != 1 or self.url(rows[0][0], target).rstrip("/") != target.rstrip("/"):
                raise SyncError("The CalDAV server could not identify this task list.")
            props = rows[0][1]
            kind = props.get(DAV + "resourcetype")
            components = props.get(CAL + "supported-calendar-component-set")
            if (kind is None or kind.find(CAL + "calendar") is None or components is None
                    or {component.get("name", "").upper() for component in components} != {"VTODO"}):
                raise SyncError("Cue can only delete calendars that the server marks as task-only.")
            data, _ = self.fetch("DELETE", target, headers={"Depth": "infinity"})
            if data.strip():
                # WebDAV can return a multi-status response for a partial collection deletion.
                self.propfind(target, "<d:resourcetype/>")
                raise SyncError("The CalDAV server did not confirm that the entire list was deleted.")
        except ResponseError as error:
            if error.status != 404:
                raise

    def tasks(self, list_url):
        body = b'''<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
            <d:prop><d:getetag/><c:calendar-data/></d:prop>
            <c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VTODO"/></c:comp-filter></c:filter>
            </c:calendar-query>'''
        data, _ = self.fetch("REPORT", list_url, body, {"Content-Type": "application/xml; charset=utf-8", "Depth": "1"})
        result = []
        for href, props in property_rows(data):
            calendar_data = props.get(CAL + "calendar-data")
            if calendar_data is None or not calendar_data.text:
                raise SyncError("A CalDAV task could not be read. Existing tasks were kept.")
            etag = props.get(DAV + "getetag")
            result.append(parse_ical(calendar_data.text, self.url(href, list_url),
                                     etag.text if etag is not None else None))
        return result

    def write(self, list_url, task, remote):
        href = task["remote_id"] or self.url(list_url.rstrip("/") + "/" + task["id"] + ".ics")
        etag = task["remote_version"]
        if task["remote_id"] and remote is None:
            if task["deleted"]:
                return None
            raise SyncError("This task was removed on the server. The local edit was kept.")
        if task["remote_id"] and (not etag or remote["remote_version"] != etag):
            raise SyncError("The server copy changed or has no version. The local edit was kept.")
        if task["deleted"]:
            if task["remote_id"]:
                self.fetch("DELETE", href, headers={"If-Match": etag})
            return None
        data = render_ical(task)
        try:
            self.fetch("PUT", href, data.encode(), {"Content-Type": "text/calendar; charset=utf-8",
                       **({"If-Match": etag} if etag else {"If-None-Match": "*"})})
        except ResponseError as error:
            if error.status != 412 or task["remote_id"]:
                raise
            existing, headers = self.fetch("GET", href, cancellable=False)
            uploaded = parse_ical(existing.decode(), href, headers.get("ETag"))
            props, _ = task_properties(calendar_lines(uploaded["raw"]))
            if props.get("UID", ("", ""))[1] == task["id"] + "@cue":
                return uploaded
            raise
        # Confirm a successful PUT even when a stop was requested during the write.
        existing, headers = self.fetch("GET", href, cancellable=False)
        return parse_ical(existing.decode(), href, headers.get("ETag"))


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag in ("br", "p", "div", "li"):
            self.parts.append("\n")


def graph_timestamp(data):
    if not isinstance(data, dict) or not isinstance(data.get("dateTime"), str):
        return None
    try:
        value = datetime.fromisoformat(data["dateTime"])
    except ValueError:
        return None
    if value.tzinfo is None:
        try:
            value = value.replace(tzinfo=ZoneInfo(data.get("timeZone") or "UTC"))
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            # Keep the calendar date usable when a legacy Windows zone is unknown.
            return value
    return value


def graph_datetime(data):
    value = graph_timestamp(data)
    if value and value.tzinfo:
        return value.astimezone(timezone.utc).isoformat(timespec="seconds")
    return None


def graph_due_date(data):
    value = graph_timestamp(data)
    if value is None:
        return None
    # Graph returns both midnight calendar dates and local deadlines expressed
    # as UTC timestamps. Only the latter need conversion to the local day.
    if value.tzinfo and value.time() != time.min:
        value = value.astimezone()
    return value.date().isoformat()


def graph_task(data):
    body = data.get("body") or {}
    notes = body.get("content") or ""
    if body.get("contentType", "").lower() == "html":
        parser = PlainHTML()
        parser.feed(notes)
        notes = "".join(parser.parts).strip()
    due = graph_due_date(data.get("dueDateTime"))
    return dict(remote_id=data["id"], remote_version=data.get("lastModifiedDateTime"), raw=json.dumps(data),
                title=data.get("title") or "Untitled task", notes=notes, due=due,
                recurrence=graph_repeat_rule(data.get("recurrence"), due),
                reminder=graph_datetime(data.get("reminderDateTime")) if data.get("isReminderOn") else None,
                priority={"high": 1, "low": 9}.get(data.get("importance"), 0),
                completed=int(data.get("status") == "completed"), completed_at=graph_datetime(data.get("completedDateTime")),
                relation_uid=data["id"], parent_uid=None)


def graph_checklist(parent_uid, item):
    key = f"{parent_uid}/checklistItems/{item['id']}"
    checked = bool(item.get("isChecked"))
    title = item.get("displayName") or "Untitled subtask"
    checked_time = item.get("checkedDateTime") if checked else None
    version = json.dumps([title, checked, checked_time])
    return dict(remote_id=key, remote_version=version, raw=json.dumps(item),
                relation_uid=key, parent_uid=parent_uid, title=title, notes="", due=None,
                reminder=None, recurrence=None, priority=0, completed=int(checked),
                completed_at=graph_datetime({"dateTime": checked_time}))


def graph_importance(priority):
    return "high" if 0 < priority < 5 else "low" if priority > 5 else "normal"


def graph_fields(task):
    base = graph_task(json.loads(task["raw"])) if task["raw"] else {}
    result = {}
    if task["title"] != base.get("title"):
        result["title"] = task["title"]
    if task["notes"] != base.get("notes"):
        result["body"] = {"contentType": "text", "content": task["notes"]}
    if task["due"] != base.get("due"):
        due = task["due"]
        result["dueDateTime"] = {"dateTime": due + "T00:00:00", "timeZone": "UTC"} if due else None
    repeat = task.get("recurrence")
    if repeat != base.get("recurrence") or (repeat and repeat != GRAPH_CUSTOM and task["due"] != base.get("due")):
        result["recurrence"] = graph_repeat(repeat, task["due"])
    if task["reminder"] != base.get("reminder"):
        result["isReminderOn"] = bool(task["reminder"])
        result["reminderDateTime"] = {"dateTime": task["reminder"][:19],
                                      "timeZone": "UTC"} if task["reminder"] else None
    importance = graph_importance(task["priority"])
    if not base or importance != graph_importance(base["priority"]):
        result["importance"] = importance
    if task["completed"] != base.get("completed"):
        result["status"] = "completed" if task["completed"] else "notStarted"
    return result


def token_request(values):
    data, _ = request("POST", MICROSOFT + "token", {"Content-Type": "application/x-www-form-urlencoded"},
                      urlencode(values).encode())
    return json.loads(data)


def microsoft_sign_in(client_id, open_browser, cancelled):
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(32)
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            path = urlsplit(self.path)
            query = parse_qs(path.query)
            returned_state = query.get("state", [])
            if (path.path != "/" or len(returned_state) != 1
                    or not secrets.compare_digest(returned_state[0], state)):
                self.send_error(404)
                return
            result.update(query)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(b"Return to Cue to finish signing in.")

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        server.timeout = 0.4
        uri = f"http://localhost:{server.server_port}"
        params = dict(client_id=client_id, response_type="code", redirect_uri=uri, scope=SCOPE,
                      response_mode="query", state=state, code_challenge=challenge, code_challenge_method="S256",
                      prompt="select_account")
        open_browser(MICROSOFT + "authorize?" + urlencode(params))
        expires = monotonic() + 180
        while not result and not cancelled.is_set() and monotonic() < expires:
            server.handle_request()
    if not result.get("code"):
        raise SyncError("Microsoft sign-in was cancelled, denied or timed out.")
    return token_request(dict(client_id=client_id, grant_type="authorization_code",
                              code=result["code"][0], redirect_uri=uri, code_verifier=verifier, scope=SCOPE))


class Microsoft:
    def __init__(self, client_id, refresh, set_refresh, *, access_token=None):
        if access_token is None:
            tokens = token_request(dict(client_id=client_id, refresh_token=refresh, grant_type="refresh_token",
                                        scope=SCOPE))
            if tokens.get("refresh_token") and tokens["refresh_token"] != refresh:
                set_refresh(tokens["refresh_token"])
            access_token = tokens["access_token"]
        self.headers = {"Authorization": "Bearer " + access_token}
        self.expand_checklist = True
        self.cancelled = None

    def api(self, method, path, values=None):
        check_sync_cancelled(self.cancelled)
        url = urljoin(GRAPH, path)
        if origin(url) != origin(GRAPH) or not urlsplit(url).path.startswith("/v1.0/"):
            raise SyncError("Microsoft returned an invalid pagination link.")
        data, _ = request(method, url, self.headers | {"Content-Type": "application/json"},
                          json.dumps(values).encode() if values is not None else None)
        return json.loads(data) if data else None

    def pages(self, path):
        seen = set()
        while path:
            check_sync_cancelled(self.cancelled)
            if path in seen:
                raise SyncError("Microsoft returned a repeated pagination link.")
            seen.add(path)
            page = self.api("GET", path)
            yield from page["value"]
            path = page.get("@odata.nextLink")

    def lists(self):
        return [(item["id"], item["displayName"]) for item in self.pages("me/todo/lists")]

    def create_list(self, name):
        created = self.api("POST", "me/todo/lists", {"displayName": name})
        return created["id"], created["displayName"]

    def delete_list(self, list_id):
        if not list_id or list_id in (".", ".."):
            raise SyncError("This Microsoft To Do list has no valid server ID.")
        path = f"me/todo/lists/{quote(list_id, safe='')}"
        try:
            current = self.api("GET", path)
            if current.get("wellknownListName") in ("defaultList", "flaggedEmails"):
                raise SyncError("Microsoft To Do does not allow deleting this built-in list.")
            self.api("DELETE", path)
        except ResponseError as error:
            if error.status != 404:
                raise

    def tasks(self, list_id, *, cached_checklists=None, publish=None, checklist_progress=None):
        base = f"me/todo/lists/{quote(list_id, safe='')}/tasks"
        tasks = []
        try:
            if self.expand_checklist:
                try:
                    tasks.extend(self.pages(base + "?$expand=checklistItems"))
                except ResponseError as error:
                    if error.status not in (400, 501):
                        raise
                    self.expand_checklist = False
                    tasks.clear()
            if not self.expand_checklist:
                tasks.extend(self.pages(base))
        except (SyncError, SyncStopped):
            if publish and tasks:
                publish([graph_task(item) for item in tasks], {})
            raise

        result = []
        remaining = []
        versions = {}
        for data in tasks:
            item = dict(data)
            checked = item.pop("checklistItems", None)
            next_page = item.pop("checklistItems@odata.nextLink", None)
            parent = graph_task(item)
            result.append(parent)
            if checked is None or next_page:
                remaining.append((parent, checked, next_page))
            else:
                result.extend(graph_checklist(parent["remote_id"], child) for child in checked)
                versions[parent["remote_id"]] = parent["remote_version"]
        if not remaining:
            return result
        if publish:
            publish(result, versions)

        downloaded = []
        versions = {}
        try:
            total = len(remaining)
            for position, (parent, checked, next_page) in enumerate(remaining):
                check_sync_cancelled(self.cancelled)
                if checklist_progress and position % 25 == 0:
                    checklist_progress(position, total)
                parent_id = parent["remote_id"]
                version = parent["remote_version"]
                cached = cached_checklists.get(parent_id) if cached_checklists else None
                if checked is None and cached is not None and cached[0] == version:
                    result.extend(graph_checklist(parent_id, json.loads(child)) for child in cached[1])
                    continue
                if checked is None:
                    next_page = base + "/" + quote(parent_id, safe="") + "/checklistItems"
                children = [graph_checklist(parent_id, child) for child in [*(checked or []), *self.pages(next_page)]]
                result.extend(children)
                downloaded.extend(children)
                versions[parent_id] = version
                if publish and len(versions) >= 100:
                    publish(downloaded, versions)
                    downloaded = []
                    versions = {}
        finally:
            if publish and versions:
                publish(downloaded, versions)
        if checklist_progress:
            checklist_progress(total, total)
        return result

    def write(self, list_id, task, remote):
        base = f"me/todo/lists/{quote(list_id, safe='')}/tasks"
        if task.get("parent_id") or task.get("parent_uid"):
            return self.write_checklist(base, task, remote)
        if not task["remote_id"]:
            if task["deleted"]:
                return None
            return graph_task(self.api("POST", base, graph_fields(task)))
        path = base + "/" + quote(task["remote_id"], safe="")
        if not remote:
            if task["deleted"]:
                return None
            raise SyncError("This task was removed on Microsoft To Do. The local edit was kept.")
        if task["deleted"]:
            if (task.get("delete_conflict_version") is not None or not task["remote_version"]
                    or remote["remote_version"] != task["remote_version"]):
                raise MicrosoftDeleteConflict(remote["remote_version"])
            self.api("DELETE", path)
            return None
        values = graph_fields(task)
        if not task["remote_version"]:
            raise SyncError("The Microsoft copy changed. The local edit was kept.")
        if remote["remote_version"] != task["remote_version"]:
            # Microsoft can bump a task's version for metadata Cue does not edit (for
            # example checklist activity). Rebase a field-level PATCH when the
            # downloaded copy did not change the same logical field.
            server_values = graph_fields(dict(remote, raw=task["raw"]))
            groups = ({"dueDateTime", "recurrence"}, {"isReminderOn", "reminderDateTime"})
            conflicts = set(values) & set(server_values)
            grouped_conflict = any(set(values) & group and set(server_values) & group for group in groups)
            if conflicts or grouped_conflict:
                LOG.debug("Microsoft edit conflict: local fields=%s, server fields=%s",
                          sorted(values), sorted(server_values))
                raise SyncError("The Microsoft copy changed. The local edit was kept.")
            LOG.debug("Rebased Microsoft edit: fields=%s", sorted(values))
        return graph_task(self.api("PATCH", path, values)) if values else remote

    def write_checklist(self, base, task, remote):
        if task["deleted"] and not remote:
            return None
        if not task.get("parent_uid"):
            raise SyncError("The parent task must sync before its subtasks.")
        parent_uid = task["parent_uid"]
        base += "/" + quote(parent_uid, safe="") + "/checklistItems"
        values = {"displayName": task["title"], "isChecked": bool(task["completed"])}
        if not task["remote_id"]:
            return graph_checklist(parent_uid, self.api("POST", base, values))
        if (not remote or remote["remote_version"] != task["remote_version"]
                or task.get("delete_conflict_version") is not None):
            if task["deleted"]:
                raise MicrosoftDeleteConflict(remote["remote_version"])
            raise SyncError("The Microsoft copy of this subtask changed. The local edit was kept.")
        path = base + "/" + quote(json.loads(remote["raw"])["id"], safe="")
        if task["deleted"]:
            self.api("DELETE", path)
            return None
        return graph_checklist(parent_uid, self.api("PATCH", path, values))
