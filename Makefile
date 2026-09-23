PREFIX ?= /usr/local
BINDIR ?= $(PREFIX)/bin
USERUNITDIR ?= $(PREFIX)/lib/systemd/user
DOCDIR ?= $(PREFIX)/share/doc/kvm-dp-recover

all: kvm-dp-recover.service

kvm-dp-recover.service: kvm-dp-recover.service.in
	sed 's|@BINDIR@|$(BINDIR)|' $< > $@

install: kvm-dp-recover.service
	install -Dm755 kvm-dp-recover $(DESTDIR)$(BINDIR)/kvm-dp-recover
	install -Dm644 kvm-dp-recover.service $(DESTDIR)$(USERUNITDIR)/kvm-dp-recover.service
	install -Dm644 config.example.toml $(DESTDIR)$(DOCDIR)/config.example.toml
	install -Dm644 README.md $(DESTDIR)$(DOCDIR)/README.md

# For one user, without root: the script in ~/.local/bin, the unit in ~/.config.
install-user:
	rm -f kvm-dp-recover.service
	$(MAKE) install PREFIX=$(HOME)/.local USERUNITDIR=$(HOME)/.config/systemd/user
	rm -f kvm-dp-recover.service

uninstall:
	rm -f $(DESTDIR)$(BINDIR)/kvm-dp-recover $(DESTDIR)$(USERUNITDIR)/kvm-dp-recover.service
	rm -rf $(DESTDIR)$(DOCDIR)

uninstall-user:
	$(MAKE) uninstall PREFIX=$(HOME)/.local USERUNITDIR=$(HOME)/.config/systemd/user

check:
	PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v

clean:
	rm -f kvm-dp-recover.service

.PHONY: all install install-user uninstall check clean
