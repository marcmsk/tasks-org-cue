import sys

from .app import Application

raise SystemExit(Application(demo="--demo" in sys.argv).run(sys.argv))
