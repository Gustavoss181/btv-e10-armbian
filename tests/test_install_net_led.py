"""Transações do instalador em diretório temporário; systemd não é executado."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("install_net_led", SOURCE / "scripts/install_net_led.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = patch.object(installer, "ROOT", Path(self.temp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.original = {}
        reference = SOURCE / "docs/references/net-led-legacy/system"
        for rel in ("etc/systemd/system/net-led.service", *installer.LEGACY):
            origin, target = reference / rel, installer.path(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            if origin.is_symlink():
                target.symlink_to(origin.readlink())
            else:
                shutil.copyfile(origin, target)
                target.chmod(origin.stat().st_mode & 0o777)
        state = installer.path(installer.STATE_FILE)
        state.write_text('''[/sys/class/leds/btv:status:net]
trigger=netdev
link_100=
brightness=0
[/sys/class/leds/btv:status:sys]
trigger=heartbeat
brightness=0
[/sys/class/leds/input0::capslock]
trigger=kbd-capslock
''')
        brightness = installer.path("sys/class/leds/btv:status:net/brightness")
        brightness.parent.mkdir(parents=True)
        brightness.write_text("1\n")
        self.original = {rel: installer.snapshot(installer.path(rel)) for rel in installer.TARGETS}
        self.commands, self.fail = [], None
        self.armbian_active = False
        runner = patch.object(installer, "run", side_effect=self.fake_run)
        runner.start()
        self.addCleanup(runner.stop)
        output = contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)

    def fake_run(self, args, check=True):
        self.commands.append(args)
        if self.fail and self.fail(args):
            self.fail = None
            raise RuntimeError("injected failure")
        value = ""
        if "is-enabled" in args:
            value = "enabled\n"
        elif "DropInPaths" in args:
            value = "\n"
        elif "ActiveState" in args:
            value = ("active" if args[2] == installer.UNIT or self.armbian_active else "failed") + "\n"
        if args == ["systemctl", "start", installer.ARMBIAN]:
            clean = installer.path(installer.STATE_FILE).read_text()
            self.assertNotIn("btv:status:sys", clean)
            self.assertNotIn("btv:status:net", clean)
            self.assertIn("input0::capslock", clean)
            self.armbian_active = True
        return subprocess.CompletedProcess(args, 0, value, "")

    def backup(self):
        return installer.path("var/backups/btv-net-led/latest").resolve()

    def assert_restored(self):
        for rel, record in self.original.items():
            self.assertEqual(installer.snapshot(installer.path(rel)), record, rel)

    def ready_status(self, phase="ready", age=0):
        status = installer.path("run/btv-net-led/status.json")
        status.parent.mkdir(parents=True, exist_ok=True)
        status.write_text(json.dumps({"phase": phase, "healthy": True,
                                      "checked_monotonic": installer.time.monotonic() - age}))

    def test_guard_precedes_first_service_stop_and_symlinks_restore_exactly(self):
        installer.apply(SOURCE)
        guard = next(i for i, args in enumerate(self.commands) if args[0] == "systemd-run")
        self.assertLess(guard, self.commands.index(["systemctl", "stop", installer.UNIT]))
        self.assertTrue(all(not installer.path(rel).exists() for rel in installer.LEGACY))
        installer.rollback(self.backup())
        self.assert_restored()

    def test_failure_while_starting_monitor_restores_all_files(self):
        self.fail = lambda args: args == ["systemctl", "start", installer.UNIT]
        with self.assertRaisesRegex(RuntimeError, "injected failure"):
            installer.apply(SOURCE)
        self.assert_restored()
        _, manifest = installer.load_manifest(self.backup())
        self.assertEqual(manifest["phase"], "rolled_back")

    def test_failed_guard_leaves_legacy_configuration(self):
        self.fail = lambda args: args[0] == "systemd-run"
        with self.assertRaises(RuntimeError):
            installer.apply(SOURCE)
        self.assert_restored()

    def test_preflight_rejects_user_drift_before_creating_backup(self):
        file = installer.path("usr/local/bin/update-net-led.sh")
        file.write_text("custom changes\n")
        with self.assertRaisesRegex(RuntimeError, "Divergência"):
            installer.apply(SOURCE)
        self.assertEqual(file.read_text(), "custom changes\n")
        self.assertFalse(installer.path("var/backups/btv-net-led").exists())
        self.assertEqual(self.commands, [])

    def test_confirm_requires_fresh_green_status(self):
        installer.apply(SOURCE)
        self.ready_status(age=60)
        with self.assertRaises(RuntimeError):
            installer.confirm(self.backup())
        self.ready_status(phase="waiting")
        with self.assertRaises(RuntimeError):
            installer.confirm(self.backup())
        self.ready_status()
        installer.confirm(self.backup())
        _, manifest = installer.load_manifest(self.backup())
        self.assertEqual(manifest["phase"], "confirmed")

    def test_late_automatic_rollback_is_noop_after_confirmation(self):
        installer.apply(SOURCE)
        self.ready_status()
        installer.confirm(self.backup())
        current = installer.path("etc/systemd/system/net-led.service").read_bytes()
        self.commands.clear()
        installer.rollback(self.backup(), automatic=True)
        self.assertEqual(self.commands, [])
        self.assertEqual(installer.path("etc/systemd/system/net-led.service").read_bytes(), current)
        installer.rollback(self.backup())
        self.assert_restored()

    def test_rollback_preserves_files_modified_after_install(self):
        installer.apply(SOURCE)
        changed = installer.path("etc/btv-net-led.json")
        changed.write_text("later user changes\n")
        with self.assertRaisesRegex(RuntimeError, "Arquivo alterado"):
            installer.rollback(self.backup())
        self.assertEqual(changed.read_text(), "later user changes\n")

    def test_malformed_armbian_state_is_rejected_before_install(self):
        for text in ("trigger=none\n", "[unexpected]\ntrigger=none\n", "[/sys/class/leds/test]\nbroken\n"):
            with self.assertRaises(RuntimeError):
                installer.clean_armbian_state(text)


if __name__ == "__main__":
    unittest.main()
