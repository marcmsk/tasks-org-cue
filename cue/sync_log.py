import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from traceback import extract_tb


LOG = logging.getLogger("cue.sync")
LOG.addHandler(logging.NullHandler())


class PrivateLogHandler(RotatingFileHandler):
    def _open(self):
        return open(self.baseFilename, self.mode, encoding=self.encoding, errors=self.errors,
                    opener=self._private_open)

    @staticmethod
    def _private_open(path, flags):
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags | no_follow, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
        except OSError:
            os.close(descriptor)
            raise
        return descriptor


def configure_sync_log(debug, *, directory=None):
    if directory is None:
        directory = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "cue"
    path = Path(directory).absolute() / "sync.log"
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    handler = None
    for existing in tuple(LOG.handlers):
        if not isinstance(existing, PrivateLogHandler):
            continue
        if Path(existing.baseFilename) == path and handler is None:
            handler = existing
        else:
            # A demo library or a second application instance can select a
            # different state directory in the same process.
            LOG.removeHandler(existing)
            existing.close()
    if handler is None:
        handler = PrivateLogHandler(path, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(handler)
    LOG.propagate = False
    path.chmod(0o600)
    LOG.setLevel(logging.DEBUG if debug else logging.INFO)
    return path


def log_unexpected(context, error):
    # Exception messages and HTTP payloads can contain private data.
    frames = extract_tb(error.__traceback__)
    location = " > ".join(f"{Path(frame.filename).name}:{frame.lineno}" for frame in frames)
    LOG.error("%s: %s (%s)", context, type(error).__name__, location)
