"""Regression checks; all display commands, sleeps and timers are mocked."""

import contextlib
import importlib.machinery
import importlib.util
from copy import deepcopy
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch


loader = importlib.machinery.SourceFileLoader(
    "kvm_dp_recover", str(Path(__file__).resolve().parent.parent / "kvm-dp-recover")
)
spec = importlib.util.spec_from_loader(loader.name, loader)
app = importlib.util.module_from_spec(spec)
loader.exec_module(app)

CONFIG = app.Config(monitors=("Acme P24", "Acme Q27 HDR"), hdr_monitors=("Acme Q27 HDR",))


class FakeDisplays(unittest.TestCase):
    """Three monitors behind a KVM, as KWin and sysfs would report them."""

    def setUp(self):
        self.config = CONFIG
        self.states = {
            "DP-1": dict(name="DP-1", enabled=True, connected=True, pos=dict(x=0, y=0), priority=2, rotation=1),
            "DP-3": dict(name="DP-3", enabled=True, connected=True, pos=dict(x=1920, y=0), priority=3, rotation=1, hdr=True, wcg=True),
            "HDMI-A-1": dict(
                name="HDMI-A-1",
                enabled=True,
                connected=True,
                pos=dict(x=4480, y=0),
                priority=1,
                rotation=1,
                currentModeId="12",
                modes=[
                    dict(id="11", name="1920x1080@60", refreshRate=60.0, size=dict(width=1920, height=1080)),
                    dict(id="12", name="1920x1080@120", refreshRate=119.982, size=dict(width=1920, height=1080)),
                    dict(id="20", name="1024x768@60", refreshRate=60.0, size=dict(width=1024, height=768)),
                ],
            ),
        }
        self.edids = {"DP-1": dict(name="Acme P24"), "DP-3": dict(name="Acme Q27 HDR"), "HDMI-A-1": dict(name="Other 27")}
        self.commands = []

        def doctor(*args):
            self.commands.append(args)
            for arg in args:
                _, name, *setting = arg.split(".")
                if setting in (["enable"], ["disable"]):
                    self.states[name]["enabled"] = setting[0] == "enable"
                elif setting[0] in ("hdr", "wcg"):
                    self.assertIn(setting[0], self.states[name], "HDR command sent to a non-HDR monitor")
                    self.states[name][setting[0]] = setting[1] == "enable"
                elif setting[0] == "position":
                    x, y = map(int, setting[1].split(","))
                    self.states[name]["pos"] = dict(x=x, y=y)
                elif setting[0] == "priority":
                    self.states[name]["priority"] = int(setting[1])
                elif setting[0] == "mode":
                    self.states[name]["currentModeId"] = setting[1]
            return ""

        def outputs():
            return [dict(deepcopy(state), edid=dict(self.edids.get(name, {}))) for name, state in self.states.items()]

        for name, replacement in (
            ("doctor", doctor),
            ("outputs", outputs),
            ("connector_status", lambda name: "connected"),
            ("log", Mock()),
        ):
            p = patch.object(app, name, side_effect=replacement)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(app.time, "sleep")
        self.sleep = p.start()
        self.addCleanup(p.stop)

    def hdr_commands(self):
        return [args for args in self.commands if any(".hdr." in arg for arg in args)]

    def swap_dp_ports(self):
        self.states["DP-1"], self.states["DP-3"] = self.states["DP-3"], self.states["DP-1"]
        self.edids["DP-1"], self.edids["DP-3"] = self.edids["DP-3"], self.edids["DP-1"]
        for name in ("DP-1", "DP-3"):
            self.states[name]["name"] = name


class RecoveryTests(FakeDisplays):
    def test_disconnect_after_disable_resumes_with_enable(self):
        recovery = app.Recovery(self.config)
        with patch.object(app, "all_connected", side_effect=[True, False]):
            self.assertFalse(recovery.run())
        self.assertEqual(recovery.stage, "enable")
        self.assertTrue(recovery.run())
        disables = [args for args in self.commands if "output.DP-1.disable" in args]
        self.assertEqual(len(disables), 1)
        self.assertTrue(all(s["enabled"] for s in self.states.values()))

    def test_automatic_recovery_retrains_but_leaves_hdr_alone(self):
        self.assertTrue(app.Recovery(self.config).run())
        self.assertIn(("output.DP-1.disable", "output.DP-3.disable"), self.commands)
        self.assertEqual(self.hdr_commands(), [])
        self.assertTrue(self.states["DP-3"]["hdr"])

    def test_interrupted_hdr_reset_retries_without_blanking_other_screens(self):
        recovery = app.Recovery(self.config, cycle_hdr=True)
        with patch.object(app, "all_connected", return_value=True), patch.object(
            app, "connector_status", return_value="disconnected"
        ):
            self.assertFalse(recovery.run())
        self.assertEqual(recovery.stage, "hdr-off")
        self.commands.clear()
        self.assertTrue(recovery.run())
        self.assertEqual(self.commands, [
            ("output.DP-3.hdr.disable", "output.DP-3.wcg.disable"),
            ("output.DP-3.hdr.enable", "output.DP-3.wcg.enable"),
        ])

    def test_disconnect_with_hdr_off_restores_it_on_retry(self):
        recovery = app.Recovery(self.config, cycle_hdr=True)
        with patch.object(app, "all_connected", return_value=True), patch.object(
            app, "connector_status", side_effect=["connected", "disconnected"]
        ):
            self.assertFalse(recovery.run())
        self.assertEqual(recovery.stage, "hdr-on")
        self.assertFalse(self.states["DP-3"]["hdr"])
        self.commands.clear()
        self.assertTrue(recovery.run())
        self.assertEqual(self.commands, [("output.DP-3.hdr.enable", "output.DP-3.wcg.enable")])

    def test_disable_timeout_still_restores_outputs_on_retry(self):
        recovery = app.Recovery(self.config)
        with patch.object(app, "doctor", side_effect=subprocess.TimeoutExpired("kscreen-doctor", 30)):
            with self.assertRaises(subprocess.TimeoutExpired):
                recovery.run()
        self.assertEqual(recovery.stage, "enable")
        self.assertTrue(recovery.run())
        self.assertFalse(any("output.DP-1.disable" in args for args in self.commands))

    def test_unapplied_hdr_command_is_not_success(self):
        recovery = app.Recovery(self.config, cycle_hdr=True)
        with patch.object(app, "doctor", return_value=""):
            self.assertFalse(recovery.run())
        self.assertEqual(recovery.stage, "hdr-off")

    def test_swapped_cables_target_the_hdr_monitor_on_its_new_port(self):
        self.swap_dp_ports()
        self.assertTrue(app.Recovery(self.config, cycle_hdr=True).run())
        self.assertEqual(self.hdr_commands(), [
            ("output.DP-1.hdr.disable", "output.DP-1.wcg.disable"),
            ("output.DP-1.hdr.enable", "output.DP-1.wcg.enable"),
        ])

    def test_cables_moved_mid_retry_are_resolved_again(self):
        recovery = app.Recovery(self.config, cycle_hdr=True)
        with patch.object(app, "all_connected", return_value=True), patch.object(
            app, "connector_status", side_effect=["connected", "disconnected"]
        ):
            self.assertFalse(recovery.run())
        self.swap_dp_ports()
        self.commands.clear()
        self.assertTrue(recovery.run())
        self.assertEqual(self.commands, [("output.DP-1.hdr.enable", "output.DP-1.wcg.enable")])

    def test_missing_hdr_monitor_never_sends_hdr_to_another_monitor(self):
        # The HDR monitor vanishes between the retrain and the HDR cycle.
        self.sleep.side_effect = lambda seconds: seconds == app.HDR_SETTLE_S and self.edids.pop("DP-3")
        self.assertFalse(app.Recovery(self.config, cycle_hdr=True).run())
        self.assertEqual(self.hdr_commands(), [])

    def test_user_selected_sdr_is_not_overridden(self):
        self.states["DP-3"].update(hdr=False, wcg=False)
        recovery = app.Recovery(self.config, cycle_hdr=True)
        self.assertTrue(recovery.run())
        self.assertFalse(self.states["DP-3"]["hdr"])
        self.assertEqual(self.hdr_commands(), [])

    def test_portrait_layout_and_priorities_survive_reset(self):
        self.swap_dp_ports()
        self.states["DP-3"]["rotation"] = 8
        self.states["DP-1"]["pos"]["x"] = 1080
        self.states["HDMI-A-1"]["pos"]["x"] = 3640
        saved = deepcopy(self.states)

        def rearrange_during_blank(seconds):
            if seconds == self.config.off_seconds:
                for state in self.states.values():
                    state["pos"] = dict(x=0, y=0)
                    state["priority"] = 1

        self.sleep.side_effect = rearrange_during_blank
        self.assertTrue(app.Recovery(self.config).run())
        self.assertEqual(self.states, saved)

    def test_hdr_monitors_are_cycled_together(self):
        self.states["DP-1"].update(hdr=True, wcg=True)
        config = app.Config(monitors=CONFIG.monitors, hdr_monitors=CONFIG.monitors)
        self.assertTrue(app.Recovery(config, cycle_hdr=True).run())
        self.assertEqual(self.hdr_commands(), [
            ("output.DP-1.hdr.disable", "output.DP-1.wcg.disable", "output.DP-3.hdr.disable", "output.DP-3.wcg.disable"),
            ("output.DP-1.hdr.enable", "output.DP-1.wcg.enable", "output.DP-3.hdr.enable", "output.DP-3.wcg.enable"),
        ])

    def test_only_the_hdr_monitors_running_hdr_are_cycled(self):
        self.states["DP-1"].update(hdr=False, wcg=False)
        config = app.Config(monitors=CONFIG.monitors, hdr_monitors=CONFIG.monitors)
        self.assertTrue(app.Recovery(config, cycle_hdr=True).run())
        self.assertFalse(self.states["DP-1"]["hdr"])
        self.assertTrue(self.states["DP-3"]["hdr"])
        self.assertFalse(any("DP-1.hdr" in arg for args in self.commands for arg in args))

    def test_retrain_only_config_never_touches_hdr(self):
        config = app.Config(monitors=CONFIG.monitors)
        self.assertTrue(app.Recovery(config, cycle_hdr=True).run())
        self.assertEqual(self.hdr_commands(), [])

    def test_drifted_mode_is_restored_by_mode_id(self):
        self.states["HDMI-A-1"]["currentModeId"] = "20"
        config = app.Config(monitors=CONFIG.monitors, modes=(("Other 27", "1920x1080@120"),))
        self.assertTrue(app.Recovery(config).run())
        self.assertIn(("output.HDMI-A-1.mode.12",), self.commands)
        self.assertEqual(self.states["HDMI-A-1"]["currentModeId"], "12")

    def test_matching_mode_is_left_alone(self):
        config = app.Config(monitors=CONFIG.monitors, modes=(("Other 27", "1920x1080@119.98"),))
        self.assertTrue(app.Recovery(config).run())
        self.assertFalse(any(".mode." in arg for args in self.commands for arg in args))

    def test_mode_without_refresh_rate_picks_highest_refresh(self):
        self.states["HDMI-A-1"]["currentModeId"] = "20"
        config = app.Config(monitors=CONFIG.monitors, modes=(("Other 27", "1920x1080"),))
        self.assertTrue(app.Recovery(config).run())
        self.assertIn(("output.HDMI-A-1.mode.12",), self.commands)

    def test_unapplied_mode_retries_without_reblanking_dp_outputs(self):
        self.states["HDMI-A-1"]["currentModeId"] = "20"
        config = app.Config(monitors=CONFIG.monitors, modes=(("Other 27", "1920x1080@120"),))
        recovery = app.Recovery(config)
        with patch.object(app, "restore_modes", side_effect=[False, True]):
            self.assertFalse(recovery.run())
            self.assertEqual(recovery.stage, "modes")
            self.commands.clear()
            self.assertTrue(recovery.run())
        self.assertEqual(self.commands, [])


class RecoverNowTests(FakeDisplays):
    def test_now_cycles_hdr_after_the_retrain(self):
        self.assertEqual(app.recover_now(self.config), 0)
        self.assertEqual(self.commands[0], ("output.DP-1.disable", "output.DP-3.disable"))
        self.assertEqual(self.commands[-2:], [
            ("output.DP-3.hdr.disable", "output.DP-3.wcg.disable"),
            ("output.DP-3.hdr.enable", "output.DP-3.wcg.enable"),
        ])

    def test_interruption_after_blanking_is_retried(self):
        with patch.object(app, "all_connected", side_effect=[True, False, True]):
            self.assertEqual(app.recover_now(self.config), 0)
        self.assertTrue(all(s["enabled"] for s in self.states.values()))

    def test_nothing_touched_is_not_retried(self):
        with patch.object(app, "all_connected", return_value=False):
            self.assertEqual(app.recover_now(self.config), 1)
        self.assertEqual(self.commands, [])
        self.sleep.assert_not_called()

    def test_hdr_only_cycles_hdr_without_blanking_outputs_or_settle_sleep(self):
        self.assertEqual(app.recover_now(self.config, hdr_only=True), 0)
        self.assertEqual(self.commands, [
            ("output.DP-3.hdr.disable", "output.DP-3.wcg.disable"),
            ("output.DP-3.hdr.enable", "output.DP-3.wcg.enable"),
        ])
        self.sleep.assert_called_once_with(app.HDR_OFF_S)
        self.assertTrue(self.states["DP-3"]["hdr"])
        self.assertTrue(self.states["DP-3"]["wcg"])

    def test_hdr_only_follows_swapped_cables(self):
        self.swap_dp_ports()
        self.assertEqual(app.recover_now(self.config, hdr_only=True), 0)
        self.assertEqual(self.commands, [
            ("output.DP-1.hdr.disable", "output.DP-1.wcg.disable"),
            ("output.DP-1.hdr.enable", "output.DP-1.wcg.enable"),
        ])

    def test_hdr_only_respects_user_selected_sdr(self):
        self.states["DP-3"].update(hdr=False, wcg=False)
        self.assertEqual(app.recover_now(self.config, hdr_only=True), 0)
        self.assertEqual(self.commands, [])
        self.sleep.assert_not_called()

    def test_hdr_only_retries_if_interrupted_after_hdr_off(self):
        with patch.object(app, "connector_status", side_effect=["connected", "disconnected", "connected"]):
            self.assertEqual(app.recover_now(self.config, hdr_only=True), 0)
        self.assertEqual(self.commands, [
            ("output.DP-3.hdr.disable", "output.DP-3.wcg.disable"),
            ("output.DP-3.hdr.enable", "output.DP-3.wcg.enable"),
        ])
        self.assertTrue(self.states["DP-3"]["hdr"])

    def test_hdr_only_does_not_retry_when_disabled_or_unconfigured(self):
        self.states["DP-3"]["enabled"] = False
        self.assertEqual(app.recover_now(self.config, hdr_only=True), 1)
        self.assertEqual(self.commands, [])
        self.sleep.assert_not_called()
        no_hdr = app.Config(monitors=CONFIG.monitors)
        self.assertEqual(app.recover_now(no_hdr, hdr_only=True), 1)
        self.assertEqual(self.commands, [])


class IdentityTests(unittest.TestCase):
    def output(self, connector, **edid):
        return dict(name=connector, edid=edid)

    def test_identical_monitors_need_a_serial(self):
        current = [self.output("DP-1", name="Other 27", serial="A1"), self.output("DP-2", name="Other 27", serial="B2")]
        with self.assertRaisesRegex(RuntimeError, "serial"):
            app.resolve(["Other 27"], current)
        self.assertEqual(app.resolve(["B2"], current)["B2"]["name"], "DP-2")

    def test_product_code_names_a_monitor_without_a_name(self):
        current = [self.output("DP-1", product="ACM0A27")]
        self.assertEqual(app.resolve(["ACM0A27"], current)["ACM0A27"]["name"], "DP-1")

    def test_identical_monitors_keep_their_connectors_in_the_layout(self):
        twin = dict(name="Other 27", product="OTH2700")
        snapshot = [dict(name="DP-1", edid=twin), dict(name="DP-2", edid=twin)]
        self.assertEqual(app.same_monitor(dict(name="DP-2", edid=twin), snapshot), "DP-2")
        self.assertIsNone(app.same_monitor(dict(name="DP-3", edid={}), snapshot))

    def test_edid_identity_decoder(self):
        edid = bytearray(128)
        edid[:8] = app.EDID_HEADER
        edid[8:12] = bytes([0x04, 0x6D, 0x27, 0x0A])  # ACM, product 0x0A27
        edid[54:72] = b"\x00\x00\x00\xfc\x00Acme Q27 HDR\n"
        edid[72:90] = b"\x00\x00\x00\xff\x00Q27A0001234\n "
        self.assertEqual(
            app.edid_identity(bytes(edid)),
            dict(product="ACM0A27", name="Acme Q27 HDR", serial="Q27A0001234"),
        )
        self.assertEqual(app.edid_identity(b""), {})
        self.assertEqual(app.edid_identity(b"\x00" * 128), {})


class ConfigTests(unittest.TestCase):
    def load(self, text):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as handle:
            handle.write(text)
        self.addCleanup(Path(handle.name).unlink)
        return app.load_config(handle.name)

    def test_full_config(self):
        config = self.load(
            'monitors = ["Acme P24", "Acme Q27 HDR"]\n'
            'hdr_monitors = ["Acme Q27 HDR"]\n'
            "quiet_seconds = 20\n"
            "recover_on_startup = false\n"
            "recover_on_wake = false\n"
            'kvm_usb_id = "1234:ABCD"\n'
            "[modes]\n"
            '"Other 27" = "1920x1080@120"\n'
        )
        self.assertEqual(
            config,
            app.Config(
                ("Acme P24", "Acme Q27 HDR"),
                ("Acme Q27 HDR",),
                20,
                4,
                recover_on_startup=False,
                recover_on_wake=False,
                kvm_usb_id="1234:abcd",
                modes=(("Other 27", "1920x1080@120"),),
            ),
        )

    def test_mistakes_are_reported(self):
        for text, message in (
            ("", "at least one monitor"),
            ('monitors = "Acme P24"', "list of monitor names"),
            ('monitors = ["A", "A"]', "twice"),
            ('monitors = ["A"]\nhdr_monitors = ["B"]', "must also be in monitors: B"),
            ('monitors = ["A"]\nquiet_seconds = 0', "at least 1"),
            ('monitors = ["A"]\noff_seconds = true', "whole number"),
            ('monitors = ["A"]\nrecover_on_startup = "no"', "true or false"),
            ('monitors = ["A"]\nrecover_on_wake = 1', "true or false"),
            ('monitors = ["A"]\nkvm_usb_id = "bad"', "VVVV:PPPP"),
            ('monitors = ["A"]\nmodes = "1920x1080"', "table"),
            ('monitors = ["A"]\n[modes]\n"Other 27" = "badmode"', "WxH"),
            ('monitors = ["A"]\nquiet = 20', "unknown setting quiet"),
            ("monitors = [", "cannot read"),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(app.ConfigError, message):
                self.load(text)

    def test_missing_config_points_at_list(self):
        with self.assertRaisesRegex(app.ConfigError, "--list"):
            app.load_config("/nonexistent/config.toml")


class ListTests(FakeDisplays):
    def test_list_marks_configured_monitors(self):
        config = app.Config(
            monitors=CONFIG.monitors,
            hdr_monitors=CONFIG.hdr_monitors,
            modes=(("Other 27", "1920x1080@120"),),
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            app.list_outputs(config)
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith("OUTPUT"))
        row = next(line for line in lines if line.startswith("DP-3"))
        self.assertIn("Acme Q27 HDR", row)
        self.assertIn("retrain + HDR on --now", row)
        hdmi = next(line for line in lines if line.startswith("HDMI-A-1"))
        self.assertIn("mode 1920x1080@120", hdmi)


def fake_device(subsystem, **props):
    dev = Mock()
    dev.get_subsystem.return_value = subsystem
    dev.get_property.side_effect = lambda key: props.get(key)
    return dev


class WatcherTests(unittest.TestCase):
    def setUp(self):
        for target in ("GUdev.Client", "Gio.bus_get_sync", "GLib.source_remove", "log"):
            # Resolve through the loaded script without putting it in sys.modules.
            owner = app
            parts = target.split(".")
            for part in parts[:-1]:
                owner = getattr(owner, part)
            p = patch.object(owner, parts[-1])
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(app.GLib, "timeout_add_seconds", return_value=123)
        self.timer = p.start()
        self.addCleanup(p.stop)
        self.watcher = app.Watcher(CONFIG)

    def test_startup_schedules_recovery(self):
        self.timer.assert_called_once_with(CONFIG.quiet_seconds, self.watcher._fire, "session startup")
        self.assertEqual(self.watcher.recovery.stage, "disable")
        self.assertFalse(self.watcher.recovery.cycle_hdr)

    def test_incomplete_recovery_retries_without_another_hotplug(self):
        self.watcher.recovery = Mock(stage="hdr-off")
        self.watcher.recovery.run.return_value = False
        for _ in range(app.MAX_ATTEMPTS - 1):
            self.watcher._fire("test")
            self.assertIsNone(self.watcher.last_recover)
            self.assertEqual(self.watcher.pending, 123)
        self.watcher._fire("last retry")
        self.assertIsNone(self.watcher.pending)
        self.assertGreater(self.watcher.retry_after, 0)

    def test_reconnect_during_incomplete_recovery_is_not_suppressed(self):
        self.watcher.recovery = Mock(stage="hdr-off")
        self.watcher.recovery.run.return_value = False
        self.watcher._fire("interrupted")
        self.timer.reset_mock()
        self.watcher.schedule("reconnected", hotplug=True)
        self.timer.assert_called_once()

    def test_own_hotplug_suppressed_after_success_but_wake_is_not(self):
        self.watcher.recovery = Mock()
        self.watcher.recovery.run.return_value = True
        self.watcher._fire("complete")
        self.timer.reset_mock()
        self.watcher.schedule("own modeset event", hotplug=True)
        self.timer.assert_not_called()
        self.watcher._on_prepare_for_sleep(None, None, None, None, None, app.GLib.Variant("(b)", (False,)))
        self.timer.assert_called_once()

    def test_wake_discards_old_timers_and_retry_backoff(self):
        self.watcher._on_prepare_for_sleep(None, None, None, None, None, app.GLib.Variant("(b)", (True,)))
        self.assertIsNone(self.watcher.pending)
        self.watcher.retry_after = app.time.monotonic() + 100
        self.watcher._on_prepare_for_sleep(None, None, None, None, None, app.GLib.Variant("(b)", (False,)))
        self.assertEqual(self.watcher.retry_after, 0)
        self.assertEqual(self.watcher.recovery.stage, "disable")
        self.assertFalse(self.watcher.recovery.cycle_hdr)
        self.timer.assert_called_with(CONFIG.quiet_seconds, self.watcher._fire, "resumed from sleep")

    def test_startup_and_wake_triggers_can_be_disabled(self):
        self.timer.reset_mock()
        cfg = app.Config(monitors=CONFIG.monitors, recover_on_startup=False, recover_on_wake=False)
        watcher = app.Watcher(cfg)
        self.timer.assert_not_called()
        watcher._on_prepare_for_sleep(None, None, None, None, None, app.GLib.Variant("(b)", (False,)))
        self.timer.assert_not_called()

    def test_kvm_usb_gate_ignores_dpms_hotplug_and_triggers_on_switch_back(self):
        self.timer.reset_mock()
        cfg = app.Config(monitors=CONFIG.monitors, recover_on_startup=False, kvm_usb_id="0abc:0def")
        with patch.object(app, "usb_device_present", return_value=True):
            watcher = app.Watcher(cfg)
        # Ordinary DPMS blank/wake DRM hotplug without KVM USB disconnect is ignored.
        watcher._on_uevent(None, "change", fake_device("drm", HOTPLUG="1"))
        self.timer.assert_not_called()

        # KVM switch away disconnects the USB hub (using kernel PRODUCT format without leading zeroes).
        usb_dev = fake_device("usb", DEVTYPE="usb_device", PRODUCT="abc/def/100")
        watcher._on_uevent(None, "remove", usb_dev)
        self.assertTrue(watcher.kvm_away)
        watcher._on_uevent(None, "change", fake_device("drm", HOTPLUG="1"))
        self.timer.assert_not_called()

        # KVM switch back reconnects the USB hub and schedules recovery; DRM hotplug extends the quiet timer.
        watcher._on_uevent(None, "add", usb_dev)
        self.assertFalse(watcher.kvm_away)
        self.assertEqual(self.timer.call_count, 1)
        watcher._on_uevent(None, "change", fake_device("drm", HOTPLUG="1"))
        self.assertEqual(self.timer.call_count, 2)

    def test_kvm_usb_disconnect_cancels_pending_untouched_recovery(self):
        self.timer.reset_mock()
        cfg = app.Config(monitors=CONFIG.monitors, recover_on_startup=False, kvm_usb_id="1234:5678")
        with patch.object(app, "usb_device_present", return_value=False):
            watcher = app.Watcher(cfg)
        usb_dev = fake_device("usb", DEVTYPE="usb_device", ID_VENDOR_ID="1234", ID_MODEL_ID="5678")
        watcher._on_uevent(None, "add", usb_dev)
        self.assertIsNotNone(watcher.pending)
        watcher._on_uevent(None, "remove", usb_dev)
        self.assertIsNone(watcher.pending)
        self.assertIsNone(watcher.recovery)
        self.assertTrue(watcher.kvm_away)

    def test_kvm_usb_gate_still_allows_wake_recovery_when_enabled(self):
        self.timer.reset_mock()
        cfg = app.Config(monitors=CONFIG.monitors, recover_on_startup=False, recover_on_wake=True, kvm_usb_id="1234:5678")
        with patch.object(app, "usb_device_present", return_value=True):
            watcher = app.Watcher(cfg)
        watcher._on_prepare_for_sleep(None, None, None, None, None, app.GLib.Variant("(b)", (False,)))
        self.timer.assert_called_once_with(cfg.quiet_seconds, watcher._fire, "resumed from sleep")


class CommandTests(unittest.TestCase):
    def test_command_failure_is_reported(self):
        with patch.object(app.subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 1, "", "Applying output configuration failed"
        )):
            with self.assertRaisesRegex(RuntimeError, "Applying output configuration failed"):
                app.doctor("output.DP-3.hdr.enable")

    def test_display_found_when_service_started_before_the_compositor(self):
        calls = []

        def run(cmd, **kw):
            calls.append((cmd, kw))
            if cmd[0] == "systemctl":
                return subprocess.CompletedProcess(cmd, 0, "HOME=/h\nWAYLAND_DISPLAY=wayland-1\nDISPLAY=:0\n", "")
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        with patch.dict(app.os.environ, {}, clear=True), patch.object(app.subprocess, "run", side_effect=run):
            app.doctor("-j")
        env = calls[-1][1]["env"]
        self.assertEqual((env["WAYLAND_DISPLAY"], env["DISPLAY"]), ("wayland-1", ":0"))
        self.assertNotIn("HOME", env)

    def test_own_display_is_kept(self):
        with patch.dict(app.os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=True), patch.object(
            app.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}", "")
        ) as run:
            app.doctor("-j")
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["env"]["WAYLAND_DISPLAY"], "wayland-0")

    def test_bare_invocation_requires_an_explicit_action(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch.object(app, "Watcher") as watcher:
            with self.assertRaises(SystemExit) as ctx:
                app.main([])
        self.assertEqual(ctx.exception.code, 2)
        watcher.assert_not_called()

    def test_watch_flag_starts_watcher_and_mainloop(self):
        loop = Mock()
        with patch.object(app, "load_config", return_value=CONFIG), patch.object(
            app, "Watcher"
        ) as watcher, patch.object(app.GLib, "MainLoop", return_value=loop):
            app.main(["--watch"])
        watcher.assert_called_once_with(CONFIG)
        loop.run.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
