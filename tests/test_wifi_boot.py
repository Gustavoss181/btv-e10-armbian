"""Testa preparação/recuperação persistente em árvore temporária, sem systemd real."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import wifi_boot_test as boot


class BootTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        values = {"BASE": root / "var/lib/test", "LOG_ROOT": root / "var/log/test",
                  "SYSTEMD": root / "etc/systemd/system", "CONTROL": root / "run/test/ctrl"}
        values["BASE"].parent.mkdir(parents=True)
        self.original = root / "original-wpa.conf"
        self.original.write_text("original configuration\n")
        for key, value in values.items():
            patcher = patch.object(boot, key, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.current_boot = "first-boot"
        self.fail = None
        self.commands = []
        for patcher in (
            patch.object(boot, "boot_id", side_effect=lambda: self.current_boot),
            patch.object(boot, "run", side_effect=self.fake_run),
            patch.object(boot, "test_process_running", return_value=False),
            patch.object(boot.sys.stdin, "isatty", return_value=True),
            patch.object(boot.getpass, "getpass", return_value="unique-test-password"),
            patch("builtins.input", return_value="test-hotspot"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        output = contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def fake_run(self, args, check=True, timeout=45):
        self.commands.append(args)
        if self.fail and self.fail(args):
            raise RuntimeError("injected command failure")
        text = ""
        if args[0] == "cat":
            text = "1\n"
        elif args[0] == "ip":
            if "-j" in args:
                text = '[{"dev":"wlan0","metric":200,"private":"do-not-emit"}]'
            else:
                text = "2: eth0 inet 192.168.15.4/24\n"
        elif args[0] == "/usr/sbin/wpa_cli":
            text = "wpa_state=SCANNING\nssid=do-not-emit\npsk=do-not-emit\n"
        elif args[0] == "/usr/bin/python3":
            text = "filtered diagnostic\n"
        elif "is-enabled" in args:
            text = "enabled\n"
        elif "LoadState" in args:
            text = "not-found\n"
        elif "DropInPaths" in args:
            text = "\n"
        elif "Type" in args:
            text = "simple\n"
        elif "ExecStart" in args:
            text = f"-c{boot.BASE}/hotspot.conf\n"
        elif "MainPID" in args:
            text = "MainPID=900\nActiveState=active\n"
        return subprocess.CompletedProcess(args, 0, text, "")

    def assert_original_preserved(self):
        self.assertEqual(self.original.read_text(), "original configuration\n")

    def test_prepare_changes_no_running_service_and_enables_only_future_boot(self):
        boot.prepare()
        self.assertFalse(any("restart" in args or "reboot" in args or "--now" in args
                             for args in self.commands))
        self.assertIn(["systemctl", "enable", boot.OBSERVER, boot.TIMER], self.commands)
        self.assertEqual((boot.BASE / "hotspot.conf").stat().st_mode & 0o777, 0o600)
        self.assertEqual(boot.BASE.stat().st_mode & 0o777, 0o700)
        units = boot.unit_files()
        self.assertIn("OnBootSec=20min", units[boot.SYSTEMD / boot.TIMER])
        self.assertNotIn("OnActiveSec", units[boot.SYSTEMD / boot.TIMER])
        for content in units.values():
            self.assertNotIn("unique-test-password", content)
            self.assertNotIn("psk=", content)
        self.assert_original_preserved()

    def test_auto_restore_cannot_fire_in_preparation_boot(self):
        boot.prepare()
        self.commands.clear()
        boot.restore(automatic=True)
        self.assertEqual(self.commands, [])
        self.assertTrue((boot.BASE / "hotspot.conf").exists())
        self.assertEqual(boot.read_state()["phase"], "prepared")

    def test_cancel_before_reboot_does_not_restart_original_wifi(self):
        boot.prepare()
        self.commands.clear()
        boot.restore()
        self.assertNotIn(["systemctl", "restart", boot.WPA], self.commands)
        self.assertFalse((boot.BASE / "hotspot.conf").exists())
        self.assertEqual(boot.read_state()["phase"], "restored")
        self.assert_original_preserved()

    def test_restore_detects_manual_wifi_restart_even_without_box_reboot(self):
        boot.prepare()
        self.commands.clear()
        with patch.object(boot, "test_process_running", return_value=True):
            boot.restore()
        self.assertIn(["systemctl", "restart", boot.WPA], self.commands)

    def test_next_boot_restore_removes_credentials_and_units_but_keeps_logs(self):
        boot.prepare()
        self.current_boot = "second-boot"
        self.commands.clear()
        boot.restore(automatic=True)
        self.assertIn(["systemctl", "restart", boot.WPA], self.commands)
        self.assertFalse((boot.BASE / "hotspot.conf").exists())
        self.assertTrue(all(not p.exists() for p in boot.unit_files()))
        logs = boot.log_dir(boot.read_state())
        self.assertTrue((logs / "before-restore.txt").exists())
        boot.cleanup()
        self.assertFalse(boot.BASE.exists())
        self.assertTrue(logs.is_dir())
        self.assert_original_preserved()

    def test_failed_restart_keeps_recovery_tools_until_retry_succeeds(self):
        boot.prepare()
        self.current_boot = "second-boot"
        self.fail = lambda args: args == ["systemctl", "restart", boot.WPA]
        with self.assertRaises(RuntimeError):
            boot.restore(automatic=True)
        self.assertTrue((boot.BASE / "hotspot.conf").exists())
        self.assertTrue((boot.SYSTEMD / boot.RESTORE).exists())
        self.assertIn("Restart=on-failure", (boot.SYSTEMD / boot.RESTORE).read_text())
        self.fail = None
        boot.restore(automatic=True)
        self.assertFalse((boot.BASE / "hotspot.conf").exists())

    def test_installation_failure_rolls_back_without_restarting_wifi(self):
        self.fail = lambda args: "enable" in args
        with self.assertRaises(RuntimeError):
            boot.prepare()
        self.assertFalse(boot.BASE.exists())
        self.assertTrue(all(not p.exists() for p in boot.unit_files()))
        self.assertNotIn(["systemctl", "restart", boot.WPA], self.commands)

    def test_existing_dropin_is_not_modified(self):
        path = next(iter(boot.unit_files()))
        path.parent.mkdir(parents=True)
        path.write_text("preexisting changes\n")
        with self.assertRaises(RuntimeError):
            boot.prepare()
        self.assertEqual(path.read_text(), "preexisting changes\n")
        self.assertFalse(boot.BASE.exists())

    def test_modified_artifacts_are_preserved_on_restore(self):
        boot.prepare()
        path = boot.SYSTEMD / boot.TIMER
        path.write_text("later user changes\n")
        with self.assertRaises(RuntimeError):
            boot.restore()
        self.assertEqual(path.read_text(), "later user changes\n")
        self.assertTrue((boot.BASE / "hotspot.conf").exists())

    def test_snapshot_excludes_ssid_psk_and_unknown_route_fields(self):
        value = json.dumps(boot.snapshot())
        self.assertNotIn("do-not-emit", value)
        self.assertIn("SCANNING", value)

    def test_export_does_not_read_credentials_or_unknown_log_files(self):
        boot.prepare()
        secret_config = (boot.BASE / "hotspot.conf").read_text()
        derived = next(line for line in secret_config.splitlines() if "psk=" in line).strip()
        (boot.log_dir(boot.read_state()) / "not-a-report.conf").write_text("do-not-export-this")
        capture = io.StringIO()
        with contextlib.redirect_stdout(capture):
            boot.export()
        self.assertNotIn(derived, capture.getvalue())
        self.assertNotIn("do-not-export-this", capture.getvalue())
        self.assertIn("filtered diagnostic", capture.getvalue())


if __name__ == "__main__":
    unittest.main()
