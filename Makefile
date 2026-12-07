PREFIX ?= /usr/local
DESTDIR ?=
APP_ID := io.github.cue_tasks.Cue
export CUE_MICROSOFT_CLIENT_ID

.PHONY: run demo check install

run:
	python3 -m cue

demo:
	python3 -m cue --demo

check:
	python3 -m unittest discover -s tests -v
	desktop-file-validate data/$(APP_ID).desktop

install:
	install -Dm755 cue-launch "$(DESTDIR)$(PREFIX)/bin/cue"
	install -d "$(DESTDIR)$(PREFIX)/share/cue/cue"
	install -m644 cue/*.py "$(DESTDIR)$(PREFIX)/share/cue/cue"
	@if [ -n "$$CUE_MICROSOFT_CLIENT_ID" ]; then \
		python3 -c 'import os, sys; from pathlib import Path; from uuid import UUID; value = UUID(os.environ["CUE_MICROSOFT_CLIENT_ID"].strip()); Path(sys.argv[1]).write_text(str(value) + "\n", encoding="utf-8")' "$(DESTDIR)$(PREFIX)/share/cue/cue/microsoft-client-id"; \
	fi
	install -Dm644 data/$(APP_ID).desktop "$(DESTDIR)$(PREFIX)/share/applications/$(APP_ID).desktop"
	install -Dm644 cue/icons/$(APP_ID).svg "$(DESTDIR)$(PREFIX)/share/icons/hicolor/scalable/apps/$(APP_ID).svg"
	install -Dm644 cue/icons/cue-calendar-off-symbolic.svg "$(DESTDIR)$(PREFIX)/share/cue/cue/icons/cue-calendar-off-symbolic.svg"
	install -Dm644 data/TASKS-ORG-LICENSE.txt "$(DESTDIR)$(PREFIX)/share/licenses/cue/TASKS-ORG-LICENSE.txt"
	install -d "$(DESTDIR)$(PREFIX)/share/dbus-1/services"
	sed 's|@PREFIX@|$(PREFIX)|g' data/$(APP_ID).service.in > "$(DESTDIR)$(PREFIX)/share/dbus-1/services/$(APP_ID).service"
	@if [ -z "$(DESTDIR)" ] && [ -n "$$DBUS_SESSION_BUS_ADDRESS" ] && command -v gdbus >/dev/null; then \
		gdbus call --session --timeout 5 --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus --method org.freedesktop.DBus.ReloadConfig >/dev/null \
			|| printf '%s\n' 'Cue was installed. If the launcher does not open, sign out and back in to refresh the session bus.' >&2; \
		if [ "$$(gdbus call --session --timeout 5 --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus --method org.freedesktop.DBus.NameHasOwner "$(APP_ID)" 2>/dev/null)" = '(true,)' ]; then \
			printf '%s\n' 'Cue is still running. Choose Menu → Quit Cue, then reopen it to load the update.'; \
		fi; \
	fi
