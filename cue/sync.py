from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from hashlib import sha256
from time import time

import gi

gi.require_version("Secret", "1")
from gi.repository import Secret

from . import APP_ID
from . import online_accounts
from .providers import CalDAV, Microsoft, MicrosoftDeleteConflict, ResponseError, SyncError, SyncStopped
from .providers import check_sync_cancelled
from .sync_log import LOG, log_unexpected


SCHEMA = Secret.Schema.new(APP_ID + ".Account", Secret.SchemaFlags.NONE,
                           {"account": Secret.SchemaAttributeType.STRING})
CHECKLIST_CACHE_SECONDS = 30 * 60


@dataclass(frozen=True)
class SyncProgress:
    account_id: str
    message: str | None
    lists_done: int = 0
    lists_total: int = 0
    refresh: bool = False


def retry_key(account):
    endpoint = account.get("endpoint", account["id"])
    username = account.get("username", "").strip().casefold()
    identity = (username or endpoint) if account["kind"] == "microsoft" else f"{endpoint}\0{username}"
    return f"sync-retry:{account['kind']}:{sha256(identity.encode()).hexdigest()}"


def sync_retry_at(store, account):
    return store.setting(retry_key(account), {}).get("until", 0)


def retry_message(account, until):
    service = "Microsoft To Do" if account["kind"] == "microsoft" else "The server"
    retry = datetime.fromtimestamp(until)
    when = retry.strftime("%H:%M" if retry.date() == datetime.now().date() else "%d %b at %H:%M")
    return f"{service} is limiting requests. Cue will retry sync after {when}."


def defer_sync(store, account, error, *, started=None):
    key = retry_key(account)
    previous = store.setting(key, {})
    attempts = min(previous.get("attempts", 0), 4)
    now = time()
    header = error.headers.get("Retry-After") or error.headers.get("retry-after")
    try:
        until = now + min(int(header), 2**31 - 1)
    except (TypeError, ValueError):
        try:
            until = parsedate_to_datetime(header).timestamp()
        except (TypeError, ValueError, OverflowError, OSError):
            until = now + 60 * 2**attempts
    until = max(until, now + 1)
    store.set_setting(key, {"until": until, "attempts": attempts + 1,
                            "started": previous.get("started", started if started is not None else now)})
    return retry_message(account, until)


def check_microsoft_access(store, account, provider):
    if sync_retry_at(store, account) > time():
        return None
    try:
        return provider.lists()
    except ResponseError as error:
        if error.status != 429:
            raise
        defer_sync(store, account, error)
        return None


def save_secret(account_id, label, value):
    if not Secret.password_store_sync(SCHEMA, {"account": account_id}, Secret.COLLECTION_DEFAULT,
                                      f"Cue — {label}", value, None):
        raise SyncError("Cue could not save the credentials to the keyring.")


def load_secret(account_id):
    value = Secret.password_lookup_sync(SCHEMA, {"account": account_id}, None)
    if value is None:
        raise SyncError("The credentials for this account are missing from the keyring.")
    return value


def clear_secret(account_id):
    Secret.password_clear_sync(SCHEMA, {"account": account_id}, None)


def make_provider(account):
    if account["kind"] == "microsoft" and account["endpoint"].startswith(online_accounts.ACCOUNT_PREFIX):
        return online_accounts.microsoft_provider(account["endpoint"].removeprefix(online_accounts.ACCOUNT_PREFIX))
    credential = load_secret(account["id"])
    if account["kind"] == "microsoft":
        return Microsoft(account["endpoint"], credential,
                         lambda new: save_secret(account["id"], account["name"], new))
    return CalDAV(account["endpoint"], account["username"], credential)


def sync_list(store, list_id, remote_list, provider, *, preview=None, started=None,
              cancelled=None, checklist_progress=None):
    check_sync_cancelled(cancelled)
    if isinstance(provider, Microsoft):
        before = store.pending(list_id)
        since = time() - CHECKLIST_CACHE_SECONDS
        cached = store.cached_checklists(list_id, min(since, started) if started is not None else since)
        for task in before:
            cached.pop(task["parent_uid"], None)

        def publish(tasks, checked_parents):
            nonlocal preview
            store.reconcile(list_id, tasks, complete=False, checked_parents=checked_parents)
            if preview:
                preview()
                preview = None

        existing = provider.tasks(remote_list, cached_checklists=cached, publish=publish,
                                  checklist_progress=checklist_progress)
        revisions = {task["id"]: task["revision"] for task in before}
        pending = [task for task in store.pending(list_id) if revisions.get(task["id"]) == task["revision"]]
    else:
        existing = provider.tasks(remote_list)
        pending = store.pending(list_id)
    index = {item["remote_id"]: item for item in existing}
    LOG.debug("%s list fetched: %d remote items, %d pending changes",
              type(provider).__name__, len(index), len(pending))
    problems = []
    try:
        for task in pending:
            check_sync_cancelled(cancelled)
            if task["sync_error"] and task["sync_error"].startswith("Check Microsoft To Do"):
                problems.append(task["sync_error"])
                continue
            try:
                if task["deleted"] and store.waiting_children(task["id"]):
                    raise SyncError("A subtask must finish syncing before its parent can be deleted.")
                if task["parent_id"] and not task["deleted"]:
                    parent = store.sync_parent(task["parent_id"])
                    server_parent = index.get(parent["remote_id"]) if parent and not parent["deleted"] else None
                    if not server_parent or not server_parent.get("relation_uid"):
                        raise SyncError("The parent task must sync before its subtasks.")
                    task["parent_uid"] = server_parent["relation_uid"]
                result = provider.write(remote_list, task, index.get(task["remote_id"]))
            except SyncError as error:
                if getattr(error, "status", None) == 429:
                    raise
                message = str(error)
                if (isinstance(provider, Microsoft) and not task["remote_id"]
                        and not task["deleted"] and getattr(error, "status", 500) >= 500
                        and (not task["parent_id"] or task["parent_uid"])):
                    message = "Check Microsoft To Do before retrying. The server may have received this new task."
                operation = "delete" if task["deleted"] else "update" if task["remote_id"] else "create"
                LOG.warning("%s %s failed: %s", type(provider).__name__, operation, message)
                if isinstance(error, MicrosoftDeleteConflict):
                    store.record_delete_conflict(task, error.remote_version, message)
                else:
                    store.sync_error(task["id"], message)
                problems.append(message)
                continue
            store.note_upload(task, result)
            if result is None:
                index.pop(task["remote_id"], None)
            else:
                index[result["remote_id"]] = result
    finally:
        store.reconcile(list_id, index.values())
    check_sync_cancelled(cancelled)
    return problems


def sync_account(store, account, *, provider=None, remote_lists=None, progress=None, cancelled=None):
    account_id = account["id"]
    kind = account["kind"]
    discovered = []
    problems = []
    throttled = None
    stopped = False
    lists_done = 0

    def report(message, refresh=False):
        if progress:
            progress(SyncProgress(account_id, message, lists_done, len(discovered), refresh))

    check_sync_cancelled(cancelled)
    retry = store.setting(retry_key(account), {})
    deadline = retry.get("until", 0)
    started = retry.get("started", time())
    if deadline > time():
        message = retry_message(account, deadline)
        store.account_message(account_id, message)
        report(None)
        LOG.debug("%s account deferred until its retry window", kind)
        return [item["id"] for item in store.lists(account_id)], message

    LOG.info("Syncing %s account", kind)
    try:
        report("Finding task lists…")
        if provider is None:
            provider = make_provider(account)
        check_sync_cancelled(cancelled)
        if isinstance(provider, (CalDAV, Microsoft)):
            provider.cancelled = cancelled
        if remote_lists is None:
            remote_lists = provider.lists()
        discovered = [(store.upsert_remote_list(account_id, remote_id, name), remote_id, name)
                      for remote_id, name in remote_lists]
        LOG.debug("%s account has %d lists", kind, len(discovered))
    except SyncStopped:
        stopped = True
    except SyncError as error:
        LOG.warning("%s list discovery failed: %s", kind, error)
        if getattr(error, "status", None) == 429:
            throttled = error
        elif (account.get("endpoint", "").startswith(online_accounts.ACCOUNT_PREFIX)
                and getattr(error, "status", None) == 403):
            problems.append("Microsoft didn’t grant access to To Do through this GNOME online account.")
        else:
            problems.append(str(error))
    except Exception as error:
        log_unexpected("Could not discover an account's task lists", error)
        problems.append("Sync was interrupted. Existing tasks were kept.")
    for position, (list_id, remote_id, name) in enumerate(discovered, start=1):
        report(f"Syncing {position} of {len(discovered)} · {name}", refresh=True)
        LOG.debug("Syncing %s list %d of %d", kind, position, len(discovered))
        try:
            problems.extend(sync_list(store, list_id, remote_id, provider, started=started, cancelled=cancelled,
                preview=lambda: report(f"Syncing subtasks for {name}…", refresh=True),
                checklist_progress=lambda done, total: report(f"{name} · {done} of {total} checklists checked")))
        except SyncStopped:
            stopped = True
            break
        except SyncError as error:
            LOG.warning("%s list %d failed: %s", kind, position, error)
            if getattr(error, "status", None) == 429:
                throttled = error
                break
            problems.append(str(error))
            if getattr(error, "status", None) == 401:
                break
        except Exception as error:
            log_unexpected("Could not sync a task list", error)
            problems.append("Sync was interrupted. Existing tasks were kept.")
        lists_done += 1
    if throttled:
        message = defer_sync(store, account, throttled, started=started)
    elif stopped:
        message = "Sync stopped"
    else:
        if deadline:
            store.set_setting(retry_key(account), {})
        message = problems[0] if problems else "Up to date"
    LOG.info("%s account sync finished: %d of %d lists checked, %d issues, status=%s",
             kind, lists_done, len(discovered), len(problems),
             "waiting to retry" if throttled else "stopped" if stopped else "failed" if problems else "up to date")
    try:
        store.account_message(account_id, message)
    finally:
        report(None, refresh=True)
    if stopped:
        raise SyncStopped
    return [list_id for list_id, _, _ in discovered], message


def sync_accounts(store, *, progress=None, cancelled=None):
    for account in store.accounts():
        sync_account(store, account, progress=progress, cancelled=cancelled)


def verify_migration(store, target_list_id, source_id):
    account_rows = store.query("""SELECT accounts.* FROM accounts JOIN lists
        ON accounts.id=lists.account_id WHERE lists.id=?""", (target_list_id,))
    if not account_rows or account_rows[0]["kind"] == "microsoft":
        raise SyncError("Select a Tasks.org or CalDAV destination list.")
    target = store.query("SELECT remote_id FROM lists WHERE id=?", (target_list_id,))[0]
    account = account_rows[0]
    provider = make_provider(account)
    problems = sync_list(store, target_list_id, target["remote_id"], provider)
    remote = {item["remote_id"]: item for item in provider.tasks(target["remote_id"])}
    fields = ("title", "notes", "due", "reminder", "priority", "completed")
    expected = ", ".join(f"source.{field} AS expected_{field}" for field in fields)
    items = store.query(f"""SELECT tasks.*, {expected}, source.parent_id AS expected_parent,
        parent_copy.remote_id AS parent_remote_id FROM tasks JOIN tasks AS source
        ON tasks.migration_key=source.id || ':' || tasks.list_id
        JOIN lists ON lists.id=source.list_id
        LEFT JOIN tasks AS parent_copy ON parent_copy.migration_key=source.parent_id || ':' || tasks.list_id
        WHERE tasks.list_id=? AND tasks.deleted=0 AND source.deleted=0 AND lists.account_id=?""",
                        (target_list_id, source_id))
    verified = 0
    for item in items:
        copy = remote.get(item["remote_id"])
        if item["dirty"] or not copy or any(item[f"expected_{field}"] != copy[field] for field in fields):
            continue
        remote_parent = remote.get(item["parent_remote_id"])
        expected_uid = remote_parent.get("relation_uid") if remote_parent else None
        if item["expected_parent"] and not expected_uid:
            continue
        if copy.get("parent_uid") == expected_uid:
            verified += 1
    store.account_message(account["id"], problems[0] if problems else "Up to date")
    return verified, len(items)
