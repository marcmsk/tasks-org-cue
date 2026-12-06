import logging

import gi

gi.require_version("Secret", "1")
from gi.repository import Secret

from . import APP_ID
from . import online_accounts
from .providers import CalDAV, Microsoft, SyncError


SCHEMA = Secret.Schema.new(APP_ID + ".Account", Secret.SchemaFlags.NONE,
                           {"account": Secret.SchemaAttributeType.STRING})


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


def sync_list(store, list_id, remote_list, provider):
    existing = provider.tasks(remote_list)
    index = {item["remote_id"]: item for item in existing}
    pending = store.pending(list_id)
    problems = []
    for task in pending:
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
            message = str(error)
            if (isinstance(provider, Microsoft) and not task["remote_id"]
                    and not task["deleted"] and getattr(error, "status", 500) >= 500
                    and (not task["parent_id"] or task["parent_uid"])):
                message = "Check Microsoft To Do before retrying. The server may have received this new task."
            store.sync_error(task["id"], message)
            problems.append(message)
            continue
        store.note_upload(task, result)
        if result is None:
            index.pop(task["remote_id"], None)
        else:
            index[result["remote_id"]] = result
    store.reconcile(list_id, index.values())
    return problems


def sync_account(store, account, *, provider=None, remote_lists=None, progress=None):
    account_id = account["id"]
    discovered = []
    problems = []

    def report(message, refresh=False):
        if progress:
            progress(account_id, message, refresh)

    try:
        report("Finding task lists…")
        if provider is None:
            provider = make_provider(account)
        if remote_lists is None:
            remote_lists = provider.lists()
        discovered = [(store.upsert_remote_list(account_id, remote_id, name), remote_id, name)
                      for remote_id, name in remote_lists]
    except SyncError as error:
        if (account.get("endpoint", "").startswith(online_accounts.ACCOUNT_PREFIX)
                and getattr(error, "status", None) == 403):
            problems.append("Microsoft didn’t grant access to To Do through this GNOME online account.")
        else:
            problems.append(str(error))
    except Exception:
        logging.exception("Could not discover an account's task lists")
        problems.append("Sync was interrupted. Existing tasks were kept.")
    for position, (list_id, remote_id, name) in enumerate(discovered, start=1):
        report(f"Syncing {position} of {len(discovered)} · {name}", refresh=True)
        try:
            problems.extend(sync_list(store, list_id, remote_id, provider))
        except SyncError as error:
            problems.append(str(error))
            if getattr(error, "status", None) in (401, 429):
                break
        except Exception:
            logging.exception("Could not sync a task list")
            problems.append("Sync was interrupted. Existing tasks were kept.")
    message = problems[0] if problems else "Up to date"
    try:
        store.account_message(account_id, message)
    finally:
        report(None, refresh=True)
    return [list_id for list_id, _, _ in discovered], message


def sync_accounts(store, *, progress=None):
    for account in store.accounts():
        sync_account(store, account, progress=progress)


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
