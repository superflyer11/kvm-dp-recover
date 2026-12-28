# kvm-dp-recover

Brings back DisplayPort monitors that stay dark after a KVM switch or waking
from sleep, on KDE Plasma (Wayland).

## The problem

You switch your KVM to another computer and back, or wake the PC from sleep.
The HDMI screens come back, but the DisplayPort ones stay black. Display
Settings still shows them as enabled, and turning them off and on again there
fixes it.

This is common with KVMs that don't emulate EDID. When you switch away, every
connector disconnects. When you switch back, the DisplayPort link is never
retrained, even though KWin (Plasma's compositor) thinks the output is
working. HDR monitors occasionally have a second version of the problem after
sleep: they stay dark until HDR is turned off and on again.

kvm-dp-recover does that off-and-on for you, at a moment when it is safe to.

## What it does

It runs as a systemd user service and watches for DRM hotplug events, wake
from sleep and login. After one of them:

1. It waits until hotplug events have stopped for 15 seconds. A modeset while
   the KVM is still bringing its links up has hung nvidia-drm hard enough to
   need a reboot, so it never hurries.
2. It checks that every monitor you listed is connected, and does nothing
   otherwise.
3. It saves the position and priority of every monitor, disables the listed
   ones for 4 seconds, then re-enables them with that layout.

It never touches HDR on its own. KWin reports a dark HDR monitor exactly like
a working one, so there is no way to tell when the HDR fix is needed, and
doing it anyway would flicker a working screen after every wake. If an HDR monitor is still dark after a wake or recovery, run
`kvm-dp-recover --hdr-only` to toggle HDR off for 3 seconds and back on
without blanking the other DisplayPort outputs, or `kvm-dp-recover --now` to
do steps 2 and 3 followed by the HDR cycle for configured HDR monitors that
were running in HDR.

Each step is checked with `kscreen-doctor` before the next one starts. If a
monitor drops out partway through, only the unfinished step is retried, up to
three times, so the other screens aren't blanked again. The hotplug events
caused by its own modeset are ignored for 30 seconds after a successful run.

Monitors are found by the identity in their EDID, not by connector name, so it
keeps working when cables move between ports.

## Requirements

- KDE Plasma 6 on Wayland, which provides `kscreen-doctor`
- Python 3.11 or newer, with PyGObject and the GUdev typelib
- A systemd user session

On Arch Linux: `pacman -S python-gobject libgudev kscreen`.
On Debian and Ubuntu, PyGObject and GUdev are `python3-gi gir1.2-gudev-1.0`.

## Install

For your user only, without root:

```sh
git clone https://github.com/superflyer11/kvm-dp-recover
cd kvm-dp-recover
make install-user
```

For all users: `sudo make install`, which installs under `/usr/local`.
On Arch you can also build a package with `makepkg -si` in `packaging/arch`.

## Configure

List your outputs and the names their monitors can be configured by:

```console
$ kvm-dp-recover --list
OUTPUT    STATE    NAME          SERIAL       PRODUCT  HDR  CONFIGURED
DP-1      enabled  Acme Q27 HDR  Q27A0001234  ACM0A27  on
DP-2      enabled  Acme P24      P24B0005678  ACM0B24  -
HDMI-A-1  enabled  Other 27      -            OTH2700  -
```

Create `~/.config/kvm-dp-recover/config.toml` naming the monitors that stay
dark, and any that need HDR cycled when you run `--now`:

```toml
monitors = ["Acme P24", "Acme Q27 HDR"]
hdr_monitors = ["Acme Q27 HDR"]
```

Any of the NAME, SERIAL or PRODUCT values works. Two identical monitors share
a name, so use their serial numbers. [config.example.toml](config.example.toml)
documents the optional settings: timing (`quiet_seconds`, `off_seconds`),
disabling startup or wake triggers (`recover_on_startup`, `recover_on_wake`),
gating DRM hotplugs on the KVM's built-in USB hub (`kvm_usb_id`) so ordinary
screen-blanking hotplugs are ignored, and restoring fallback resolutions under
`[modes]`. Run `--list` again to check that the CONFIGURED column matches what
you meant.

Then start the service:

```sh
systemctl --user daemon-reload
systemctl --user enable --now kvm-dp-recover.service
```

It runs a first recovery 15 seconds after it starts, which blanks the listed
monitors for a few seconds. It does the same after every login.

## Use

Watch what it does:

```sh
journalctl --user -u kvm-dp-recover -f
```

Run a recovery by hand, including the HDR cycle: `kvm-dp-recover --now`.
Cycle HDR only, without blanking DisplayPort outputs: `kvm-dp-recover --hdr-only`.
Run the watcher in the foreground (what the systemd unit runs): `kvm-dp-recover --watch`.

If a screen stays dark and the kernel log shows `Pageflip timed out` or
`Flip event timeout`, the NVIDIA driver is hung and no modeset will help.
Reboot. If recoveries start while your KVM is still settling, raise
`quiet_seconds`.

## Limitations

- KDE Plasma only. Other desktops would need a replacement for `kscreen-doctor`.
- The listed monitors are always re-enabled, even if you had turned one off.
- It has been tested on one setup: an NVIDIA card (nvidia-open driver) on
  Plasma 6.7, with an HDMI and DisplayPort KVM that has no EDID emulation.
  Reports from other hardware are welcome.
- It treats the symptom. The real fix is a KVM with EDID emulation, or
  DisplayPort EDID emulators between the KVM and the PC.

## Development

```sh
make check
```

The tests replace every display command, timer and sleep with a fake, so they
never touch your screens.

## Uninstall

```sh
systemctl --user disable --now kvm-dp-recover.service
make uninstall-user    # or: sudo make uninstall
```

## License

MIT
