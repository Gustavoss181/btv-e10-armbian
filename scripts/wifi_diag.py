#!/usr/bin/env python3
"""Diagnóstico de leitura: saída filtrada, sem configurações ou logs brutos."""

import datetime
import glob
import json
import os
from pathlib import Path
import re
import subprocess


UNITS = ("wpa_supplicant@wlan0.service", "wpa_supplicant.service",
         "systemd-networkd.service", "networkd-dispatcher.service")
NUMERIC_OPTIONS = {"ap_scan", "scan_interval", "fast_reauth", "disabled",
                   "scan_ssid", "priority", "mode", "update_config"}
NETWORK_OPTIONS = {"Name", "Type", "MACAddress", "DHCP", "IgnoreCarrierLoss",
                   "RouteMetric", "IPv6AcceptRA", "RequiredForOnline",
                   "ActivationPolicy", "ClientIdentifier", "UseRoutes",
                   "UseGateway", "DNSDefaultRoute"}
STATUS_OPTIONS = {"wpa_state", "ip_address", "address", "bssid", "freq", "id",
                  "key_mgmt", "pairwise_cipher", "group_cipher"}


def run(args):
    try:
        result = subprocess.run(args, text=True, capture_output=True, timeout=20)
        # Erros não são repassados: podem conter conteúdo sensível de arquivos.
        return result.returncode, result.stdout
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


def safe_wpa_config(text):
    """Lista positiva; nunca devolve SSID, PSK, identidade ou senhas."""
    lines = []
    profiles = 0
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if key == "network" and value.startswith("{"):
            profiles += 1
        elif key in NUMERIC_OPTIONS:
            value = value.split("#", 1)[0].strip()
            if re.fullmatch(r"-?\d+", value):
                lines.append(f"{key}={value}")
        elif key in {"ctrl_interface", "autoscan", "bgscan", "bssid",
                     "freq_list", "scan_freq", "key_mgmt"}:
            lines.append(f"{key}=[configurado; valor omitido]")
    return [f"perfis={profiles}", *lines]


def safe_events(text):
    """Extrai categorias de eventos; nunca imprime o MESSAGE original."""
    output = []
    for raw in text.splitlines():
        try:
            row = json.loads(raw)
        except (ValueError, TypeError):
            continue
        message = row.get("MESSAGE", "")
        if not isinstance(message, str):
            continue
        if row.get("_SYSTEMD_UNIT") not in UNITS and row.get("_TRANSPORT") != "kernel":
            continue
        events = re.findall(r"\bCTRL-EVENT-[A-Z0-9-]+\b", message)
        categories = {
            "scan": r"scan|scanning", "DHCP": r"\bDHCP[v46]*\b",
            "carrier": r"carrier", "authentication": r"authenticat",
            "association": r"associat", "timeout": r"timed? ?out|timeout",
            "failure": r"fail|error", "driver": r"rtl8189|8189fs|SDIO",
            "wrong_key": r"WRONG_KEY|pre-shared key may be incorrect|4-Way Handshake failed",
        }
        events += [name for name, pattern in categories.items()
                   if re.search(pattern, message, re.I)]
        if not events:
            continue
        try:
            stamp = datetime.datetime.fromtimestamp(
                int(row["__REALTIME_TIMESTAMP"]) / 1_000_000,
                datetime.timezone.utc).isoformat()
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            stamp = "[hora indisponível]"
        source = row.get("_SYSTEMD_UNIT", "kernel")
        if source not in UNITS:
            source = "kernel"
        output.append(f"{stamp} {source}: {', '.join(dict.fromkeys(events))}")
    return output


def section(label, args):
    print(f"\n### {label}")
    code, text = run(args)
    print(text.strip() if code == 0 else f"[consulta indisponível: código {code}]")


def main():
    if os.geteuid() != 0:
        raise SystemExit("Execute com sudo para incluir estado e eventos do sistema.")
    print("BTV E10 — diagnóstico Wi-Fi de leitura")
    print("UTC:", datetime.datetime.now(datetime.timezone.utc).isoformat())
    print("Credenciais, SSIDs, configuração completa e mensagens brutas não são coletados.")
    print("O relatório inclui IPs/MACs; eventos são resumidos e podem perder detalhes.")
    section("Kernel e uptime", ["uname", "-r"])
    section("Tempo desde o boot", ["cat", "/proc/uptime"])
    for unit in UNITS:
        section(unit, ["systemctl", "show", unit, "-p", "ActiveState", "-p", "SubState",
                       "-p", "MainPID", "-p", "Restart", "-p", "NRestarts",
                       "-p", "ExecMainStatus", "-p", "ActiveEnterTimestamp"])
    section("Endereços", ["ip", "-br", "address"])
    section("Rotas IPv4", ["ip", "-4", "route"])
    section("Rotas padrão IPv6", ["ip", "-6", "route", "show", "default"])
    # iw link contém SSID: só reaproveitar campos fixos de estado/sinal/frequência.
    print("\n### Associação Wi-Fi (SSID omitido)")
    code, link = run(["/usr/sbin/iw", "dev", "wlan0", "link"])
    if code == 0:
        for line in link.splitlines():
            if re.match(r"\s*(Connected to |Not connected\.|freq:|signal:|tx bitrate:)", line):
                print(line.strip())
    else:
        print(f"[iw indisponível: código {code}]")
    section("Economia de energia", ["/usr/sbin/iw", "dev", "wlan0", "get", "power_save"])
    print("\n### Estado wpa_supplicant (campos permitidos)")
    for socket in ("/run/wpa_supplicant", "/run/btv-hotspot-test/ctrl",
                   "/run/btv-hotspot-boot/ctrl"):
        code, status = run(["/usr/sbin/wpa_cli", "-p", socket, "-i", "wlan0", "status"])
        fields = [line for line in status.splitlines()
                  if line.partition("=")[0] in STATUS_OPTIONS]
        print(socket, ":", "\n".join(fields) if fields else f"[sem estado; código {code}]")
    print("\n### Opções do perfil original (lista positiva)")
    config = Path("/etc/wpa_supplicant/wpa_supplicant-wlan0.conf")
    try:
        print("\n".join(safe_wpa_config(config.read_text())))
    except OSError:
        print("[arquivo indisponível]")
    print("\n### Opções de rede (lista positiva; sem YAML/arquivos completos)")
    for filename in sorted(glob.glob("/etc/systemd/network/*.network") +
                           glob.glob("/run/systemd/network/*.network")):
        print(filename)
        try:
            for line in Path(filename).read_text().splitlines():
                key, sep, value = line.strip().partition("=")
                if sep and key in NETWORK_OPTIONS:
                    print(f"  {key}={value}")
        except OSError:
            print("  [indisponível]")
    print("\n### NET lógico")
    for field in ("brightness", "trigger"):
        try:
            print(field, Path("/sys/class/leds/btv:status:net", field).read_text().strip())
        except OSError:
            print(field, "[indisponível]")
    print("\n### Eventos resumidos do boot atual (últimos 30 minutos, até 1500 entradas)")
    args = ["journalctl", "-b", "--since=-30min", "-n", "1500", "-o", "json", "--no-pager"]
    for unit in UNITS:
        args += ["-u", unit]
    code, logs = run(args)
    print("\n".join(safe_events(logs)) or f"[sem eventos classificados; consulta={code}]")
    print("\n### Eventos resumidos do kernel neste boot (até 1500 entradas)")
    code, logs = run(["journalctl", "-b", "-k", "-n", "1500", "-o", "json", "--no-pager"])
    print("\n".join(safe_events(logs)) or f"[sem eventos classificados; consulta={code}]")


if __name__ == "__main__":
    main()
