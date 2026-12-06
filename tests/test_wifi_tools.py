"""Verifica sigilo da coleta e limpeza/rollback sem tocar em rede ou systemd."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


def load(name):
    path = Path(__file__).resolve().parents[1] / "scripts" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


diag = load("wifi_diag")
hotspot = load("wifi_hotspot_test")


class SecretFiltering(unittest.TestCase):
    def test_configuration_excludes_credentials_and_inline_comments(self):
        output = "\n".join(diag.safe_wpa_config('''
ctrl_interface=/run/secret-path
network={
    ssid="private-network"
    psk="unique-secret-password"
    identity="private-user"
    private_key_passwd="unique-secret-key"
    password="unique-secret-enterprise"
    disabled=0 # unique-secret-comment
    priority="unique-secret-invalid-numeric-value"
    bgscan="unique-secret-scan"
}
'''))
        self.assertIn("perfis=1", output)
        self.assertIn("disabled=0", output)
        for forbidden in ("unique-secret", "private-network", "private-user", "secret-path"):
            self.assertNotIn(forbidden, output)

    def test_event_summary_never_repeats_raw_messages(self):
        row = {"MESSAGE": 'CTRL-EVENT-SSID-TEMP-DISABLED ssid="private-network" '
               'password="unique-secret" reason=WRONG_KEY',
               "_SYSTEMD_UNIT": "wpa_supplicant@wlan0.service",
               "__REALTIME_TIMESTAMP": "0"}
        result = "\n".join(diag.safe_events(json.dumps(row)))
        self.assertIn("CTRL-EVENT-SSID-TEMP-DISABLED", result)
        self.assertNotIn("unique-secret", result)
        self.assertNotIn("private-network", result)

    def test_ssid_cannot_inject_configuration_and_plaintext_password_is_absent(self):
        config = hotspot.make_config('x"\nnetwork={', "unique-password")
        self.assertEqual(config.count("network={"), 1)
        self.assertNotIn("unique-password", config)
        self.assertRegex(config, r"psk=[0-9a-f]{64}\n")


class RuntimeProfile(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.original = self.root / "original.conf"
        self.original.write_text("original profile must remain unchanged\n")
        runtime = self.root / "run" / "btv-hotspot-test"
        runtime.parent.mkdir()
        values = {"RUNTIME": runtime, "CONFIG": runtime / "wpa.conf",
                  "DROPIN": self.root / "systemd" / "90-test.conf"}
        values["OVERRIDE"] = f"[Service]\nExecStart=\nExecStart=test -c{values['CONFIG']}\n"
        for name, value in values.items():
            patcher = patch.object(hotspot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.commands = []
        self.fail_timer = False
        self.fail_start = False
        self.old_umask = os.umask(0o022)
        self.addCleanup(os.umask, self.old_umask)

    def fake_run(self, args, check=True):
        self.commands.append(args)
        if args[0] == "systemd-run" and self.fail_timer:
            raise RuntimeError("simulated timer failure")
        if args == ["systemctl", "restart", hotspot.UNIT] and self.fail_start:
            self.fail_start = False
            raise RuntimeError("simulated restart failure")
        text = ""
        if args[0] == "cat":
            text = "1\n"
        elif args[0] == "ip":
            text = "2: eth0 inet 192.168.15.4/24\n"
        elif "LoadState" in args:
            text = "not-found\n"
        elif "Type" in args:
            text = "simple\n"
        elif "ExecStart" in args:
            text = f"-c{hotspot.CONFIG}\n"
        return subprocess.CompletedProcess(args, 0, text, "")

    def begin(self):
        with patch.object(hotspot, "run", side_effect=self.fake_run), \
             patch.object(hotspot.sys.stdin, "isatty", return_value=True), \
             patch("builtins.input", side_effect=["test-hotspot", ""]), \
             patch.object(hotspot.getpass, "getpass", return_value="unique-password"):
            hotspot.start()

    def assert_clean(self):
        self.assertFalse(hotspot.DROPIN.exists())
        self.assertFalse(hotspot.RUNTIME.exists())
        self.assertEqual(self.original.read_text(), "original profile must remain unchanged\n")

    def test_profile_is_private_and_restore_preserves_original(self):
        self.begin()
        self.assertEqual(hotspot.RUNTIME.stat().st_mode & 0o777, 0o700)
        self.assertEqual(hotspot.CONFIG.stat().st_mode & 0o777, 0o600)
        timer = next(i for i, cmd in enumerate(self.commands) if cmd[0] == "systemd-run")
        restart = self.commands.index(["systemctl", "restart", hotspot.UNIT])
        self.assertLess(timer, restart)
        with patch.object(hotspot, "run", side_effect=self.fake_run):
            hotspot.restore()
        self.assert_clean()

    def test_timer_failure_leaves_no_override_or_credentials(self):
        self.fail_timer = True
        with self.assertRaisesRegex(RuntimeError, "timer failure"):
            self.begin()
        self.assert_clean()

    def test_restart_failure_restores_original_unit(self):
        self.fail_start = True
        with self.assertRaisesRegex(RuntimeError, "restart failure"):
            self.begin()
        self.assertEqual(self.commands.count(["systemctl", "restart", hotspot.UNIT]), 2)
        self.assert_clean()

    def test_existing_dropin_is_not_overwritten(self):
        hotspot.DROPIN.parent.mkdir()
        hotspot.DROPIN.write_text("existing changes\n")
        with self.assertRaises(RuntimeError):
            self.begin()
        self.assertEqual(hotspot.DROPIN.read_text(), "existing changes\n")
        self.assertEqual(self.commands, [])

    def test_password_is_not_requested_in_noninteractive_session(self):
        with patch.object(hotspot.sys.stdin, "isatty", return_value=False), \
             patch.object(hotspot.getpass, "getpass") as prompt:
            with self.assertRaisesRegex(RuntimeError, "terminal interativo"):
                hotspot.start()
        prompt.assert_not_called()
        self.assertFalse(hotspot.RUNTIME.exists())


if __name__ == "__main__":
    unittest.main()
