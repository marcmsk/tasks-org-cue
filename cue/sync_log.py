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
                    opener=lambda path, flags: os.open(path, flags, 0o600))


def configure_sync_log(debug, *, directory=None):
    if directory is None:
        directory = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "cue"
    path = Path(directory).absolute() / "sync.log"
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not any(isinstance(handler, PrivateLogHandler) for handler in LOG.handlers):
        handler = PrivateLogHandler(path, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(handler)
        LOG.propagate = False
    LOG.setLevel(logging.DEBUG if debug else logging.INFO)
    return path


def log_unexpected(context, error):
    # Exception messages and HTTP payloads can contain private data.
    frames = extract_tb(error.__traceback__)
    location = " > ".join(f"{Path(frame.filename).name}:{frame.lineno}" for frame in frames)
    LOG.error("%s: %s (%s)", context, type(error).__name__, location)
