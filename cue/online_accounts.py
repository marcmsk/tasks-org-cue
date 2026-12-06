import gi
from gi.repository import Gio, GLib

from .providers import Microsoft, SyncError


MICROSOFT_PROVIDER = "ms_graph"
ACCOUNT_PREFIX = "goa:"


def goa_library():
    try:
        gi.require_version("Goa", "1.0")
        from gi.repository import Goa
    except (ImportError, ValueError):
        raise SyncError("Install GNOME Online Accounts to use the system Microsoft sign-in.") from None
    return Goa


def microsoft_accounts(client):
    return [obj for obj in client.get_accounts() if (account := obj.get_account())
            and account.props.provider_type == MICROSOFT_PROVIDER and not account.props.is_temporary]


def tasks_enabled(obj):
    # Microsoft 365 exposes tasks alongside calendars in GNOME's account settings.
    return obj.get_calendar() is not None and not obj.get_account().props.calendar_disabled


def ready_to_sync(obj):
    return tasks_enabled(obj) and not obj.get_account().props.attention_needed


def microsoft_provider(account_id):
    try:
        client = goa_library().Client.new_sync(None)
        obj = next((item for item in microsoft_accounts(client)
                    if item.get_account().props.id == account_id), None)
        if obj is None:
            raise SyncError("This Microsoft account was removed from GNOME Online Accounts.")
        if not tasks_enabled(obj):
            raise SyncError("Enable Calendars for this Microsoft account in GNOME Online Accounts to sync tasks.")
        if obj.get_account().props.attention_needed:
            raise SyncError("Sign in again to this Microsoft account in GNOME Online Accounts.")
        oauth = obj.get_oauth2_based()
        if not oauth:
            raise SyncError("GNOME Online Accounts did not provide Microsoft sign-in.")
        token, _expires = oauth.call_get_access_token_sync(None)
        if not token:
            raise SyncError("Sign in again to this Microsoft account in GNOME Online Accounts.")
    except GLib.Error:
        raise SyncError("Could not retrieve Microsoft sign-in. Check the account in GNOME Online Accounts.") from None
    return Microsoft(None, None, None, access_token=token)


def open_microsoft_settings(account_id=None):
    settings = GLib.find_program_in_path("gnome-control-center")
    if not settings:
        raise SyncError("Open GNOME Settings → Online Accounts to sign in to Microsoft 365.")
    arguments = [account_id] if account_id else ["add", MICROSOFT_PROVIDER]
    try:
        Gio.Subprocess.new([settings, "online-accounts", *arguments],
                           Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE)
    except GLib.Error:
        raise SyncError("Cue couldn’t open GNOME Online Accounts.") from None
