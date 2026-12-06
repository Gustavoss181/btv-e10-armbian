"""Estados, critérios por interface, cache e protocolo; sem LED/rede reais."""

import importlib.util
import json
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import patch


file = Path(__file__).resolve().parents[1] / "system/usr/local/lib/btv-net-led/monitor.py"
spec = importlib.util.spec_from_file_location("net_led_monitor", file)
monitor = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = monitor
spec.loader.exec_module(monitor)


def interface(name, address=None):
    return {"ifname": name, "flags": ["UP"], "addr_info": (
        [{"local": address, "prefixlen": 24}] if address else [])}


def route(name, prefix="192.168.15.0/24"):
    return {"dst": prefix, "dev": name, "scope": "link"}


class StateTests(unittest.TestCase):
    def setUp(self):
        self.machine = monitor.StateMachine(monitor.config_from({}), 0)
        self.good = monitor.Health(True, "ssh_local_pronto", "wlan0", "192.168.15.12")
        self.bad = monitor.Health(False, "ssh_inativo")

    def test_startup_grace_and_confirmation(self):
        self.machine.update(self.bad, 59)
        self.assertEqual(self.machine.phase, "waiting")
        self.machine.update(self.bad, 60)
        self.assertEqual(self.machine.phase, "unavailable")
        for t in (62, 64):
            self.machine.update(self.good, t)
            self.assertEqual(self.machine.phase, "waiting")
        self.machine.update(self.good, 66)
        self.assertEqual(self.machine.phase, "ready")

    def test_failure_grace_is_not_extended_by_repeated_failures(self):
        for t in (0, 2, 4):
            self.machine.update(self.good, t)
        self.machine.update(self.bad, 6)
        self.machine.update(self.bad, 35)
        self.assertEqual(self.machine.phase, "waiting")
        self.machine.update(self.bad, 36)
        self.assertEqual(self.machine.phase, "unavailable")

    def test_flapping_does_not_accumulate_successes(self):
        for t in range(20):
            self.machine.update(self.good if t % 2 else self.bad, t * 2)
        self.assertNotEqual(self.machine.phase, "ready")

    def test_transitions_colors_and_stable_healthy_switch(self):
        self.assertEqual([self.machine.color(t) for t in (0, 1, 2)], [0, 1, 0])
        for t in (0, 2, 4):
            self.machine.update(self.good, t)
        self.machine.update(monitor.Health(True, "ssh_local_pronto", "eth0", "192.168.15.4"), 6)
        self.assertEqual(self.machine.phase, "ready")
        self.assertEqual(self.machine.color(7), 1)


class CandidateTests(unittest.TestCase):
    def test_cannot_combine_ethernet_carrier_with_wifi_ip(self):
        found, _ = monitor.candidates(monitor.config_from({}),
            [interface("eth0"), interface("wlan0", "192.168.15.12")],
            [route("wlan0")], {"eth0": "1", "wlan0": "0"}, {"0.0.0.0"})
        self.assertEqual(found, [])

    def test_same_interface_route_without_internet_is_sufficient(self):
        found, _ = monitor.candidates(monitor.config_from({}),
            [interface("wlan0", "192.168.15.12")], [route("wlan0")],
            {"wlan0": "1"}, {"0.0.0.0"})
        self.assertEqual(found, [("wlan0", "192.168.15.12")])

    def test_localhost_only_listener_does_not_count(self):
        found, reasons = monitor.candidates(monitor.config_from({}),
            [interface("wlan0", "192.168.15.12")], [route("wlan0")],
            {"wlan0": "1"}, {"127.0.0.1"})
        self.assertFalse(found)
        self.assertIn("wlan0:ssh_sem_escuta_ipv4", reasons)

    def test_link_local_and_missing_local_route_do_not_count(self):
        for ip in ("169.254.1.2", "127.0.0.1", "0.0.0.0", "224.0.0.1", "192.168.15.12"):
            found, _ = monitor.candidates(monitor.config_from({}),
                [interface("wlan0", ip)], [], {"wlan0": "1"}, {"*"})
            self.assertFalse(found)

    def test_parser_ignores_other_ports(self):
        text = "LISTEN 0 128 127.0.0.1:22 0.0.0.0:*\nLISTEN 0 64 0.0.0.0:80 0.0.0.0:*"
        self.assertEqual(monitor.listening_addresses(text, 22), {"127.0.0.1"})


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.now, self.pid, self.active = 0, "100", True
        self.address = "192.168.15.12"
        self.carriers = {"eth0": "0", "wlan0": "1"}
        self.probes = []
        self.probe_result = True
        self.collector = monitor.Collector(monitor.config_from({}), self.query, self.probe,
                                           lambda: self.now, lambda n: self.carriers[n])

    def query(self, args):
        if args[0] == "systemctl":
            return f"ActiveState={'active' if self.active else 'inactive'}\nSubState=running\nMainPID={self.pid}\nActiveEnterTimestampMonotonic=1000\n"
        if args[0] == "ss":
            return "LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n"
        if "address" in args:
            return json.dumps([interface("wlan0", self.address)])
        return json.dumps([route("wlan0")])

    def probe(self, *args):
        self.probes.append(args)
        return self.probe_result

    def test_one_probe_per_minute_then_refresh(self):
        for now in (0, 2, 4, 10, 59):
            self.now = now
            self.assertTrue(self.collector.collect().ready)
        self.assertEqual(len(self.probes), 1)
        self.now = 60
        self.collector.collect()
        self.assertEqual(len(self.probes), 2)

    def test_failure_is_also_cached_to_avoid_probe_storm(self):
        self.probe_result = False
        for now in range(0, 60, 2):
            self.now = now
            self.assertFalse(self.collector.collect().ready)
        self.assertEqual(len(self.probes), 1)

    def test_process_change_invalidates_cached_success(self):
        self.assertTrue(self.collector.collect().ready)
        self.pid = "101"
        self.probe_result = False
        self.assertFalse(self.collector.collect().ready)
        self.assertEqual(len(self.probes), 2)

    def test_service_down_is_detected_without_waiting_for_probe_expiry(self):
        self.assertTrue(self.collector.collect().ready)
        self.active = False
        self.assertEqual(self.collector.collect().reason, "ssh_inativo")
        self.assertEqual(len(self.probes), 1)

    def test_carrier_loss_drops_stale_success(self):
        self.assertTrue(self.collector.collect().ready)
        self.carriers["wlan0"] = "0"
        self.assertFalse(self.collector.collect().ready)
        self.carriers["wlan0"] = "1"
        self.probe_result = False
        self.assertFalse(self.collector.collect().ready)
        self.assertEqual(len(self.probes), 2)

    def test_failed_query_is_unhealthy(self):
        self.collector.query = lambda _: (_ for _ in ()).throw(RuntimeError("failed"))
        self.assertEqual(self.collector.collect().reason, "consulta_indisponivel")


class ProtocolTests(unittest.TestCase):
    def probe(self, chunks):
        class Connection:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def settimeout(self, _): pass
            def bind(self, addr): self.bound = addr
            def connect(self, addr): self.connected = addr
            def recv(self, _): return next(chunks, b"")
        conn = Connection()
        with patch.object(monitor.socket, "socket", return_value=conn):
            result = monitor.probe_ssh("192.168.15.12", 22, 1)
        self.assertEqual(conn.bound, ("192.168.15.12", 0))
        return result

    def test_fragmented_identification_and_pre_banner(self):
        self.assertTrue(self.probe(iter([b"notice\r\nSS", b"H-2.0-OpenSSH_test\r\n"])))

    def test_http_and_incomplete_identification_are_rejected(self):
        self.assertFalse(self.probe(iter([b"HTTP/1.1 200 OK\r\n"])))
        self.assertFalse(self.probe(iter([b"SSH-2.0-truncated"])))

    def test_timeout_is_unhealthy(self):
        with patch.object(monitor.socket, "socket", side_effect=socket.timeout):
            self.assertFalse(monitor.probe_ssh("192.168.15.12", 22, 1))


if __name__ == "__main__":
    unittest.main()
