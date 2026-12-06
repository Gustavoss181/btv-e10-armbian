#!/usr/bin/env python3
"""Ensaio de hotspot persistente por reboot, sem reiniciar a box na preparação."""

import argparse
import datetime
import fcntl
import getpass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid
import warnings

from wifi_hotspot_test import make_config


BASE = Path("/var/lib/btv-hotspot-boot-test")
LOG_ROOT = Path("/var/log/btv-hotspot-boot-test")
SYSTEMD = Path("/etc/systemd/system")
CONTROL = Path("/run/btv-hotspot-boot/ctrl")
WPA = "wpa_supplicant@wlan0.service"
OBSERVER = "btv-hotspot-boot-observe.service"
RESTORE = "btv-hotspot-boot-restore.service"
TIMER = "btv-hotspot-boot-restore.timer"
LOCK = Path("/run/lock/btv-hotspot-boot-test.lock")
MARKER = "btv-hotspot-boot-test-v1\n"


def run(args, check=True, timeout=45):
    try:
        result = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"Comando indisponível ou expirou: {args[0]}") from error
    if check and result.returncode:
        raise RuntimeError(f"Falhou: {' '.join(map(str, args))} (código {result.returncode})")
    return result


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def unit_files():
    """Os arquivos fixos nunca contêm SSID ou PSK."""
    return {
        SYSTEMD / f"{WPA}.d/90-btv-hotspot-boot.conf": (
            "[Service]\nRuntimeDirectory=btv-hotspot-boot\nRuntimeDirectoryMode=0700\n"
            "ExecStart=\n"
            f"ExecStart=/usr/sbin/wpa_supplicant -c{BASE}/hotspot.conf -iwlan0\n"),
        SYSTEMD / OBSERVER: (
            "[Unit]\nDescription=BTV hotspot boot diagnostic observer\n"
            f"Before={WPA}\nAfter=local-fs.target\n"
            "[Service]\nType=simple\nUMask=0077\n"
            f"ExecStart=/usr/bin/python3 {BASE}/wifi_boot_test.py observe\n"
            "[Install]\nWantedBy=multi-user.target\n"),
        SYSTEMD / RESTORE: (
            "[Unit]\nDescription=Restore original BTV Wi-Fi after boot test\n"
            "[Service]\nType=oneshot\nUMask=0077\nTimeoutStartSec=180\n"
            "Restart=on-failure\nRestartSec=30s\n"
            f"ExecStart=/usr/bin/python3 {BASE}/wifi_boot_test.py auto-restore\n"),
        SYSTEMD / TIMER: (
            "[Unit]\nDescription=Restore BTV Wi-Fi 20 minutes after boot\n"
            "[Timer]\nOnBootSec=20min\nAccuracySec=1s\n"
            f"Unit={RESTORE}\n[Install]\nWantedBy=timers.target\n"),
    }


def read_state():
    if BASE.is_symlink() or not BASE.is_dir():
        raise RuntimeError("Teste não está instalado ou já foi limpo.")
    if BASE.stat().st_uid != os.geteuid() or BASE.stat().st_mode & 0o077:
        raise RuntimeError("Diretório do teste com propriedade/permissões inesperadas.")
    if (BASE / "marker").read_text() != MARKER:
        raise RuntimeError("Diretório não pertence a este teste.")
    state = json.loads((BASE / "state.json").read_text())
    if not isinstance(state.get("id"), str) or not state["id"].isalnum():
        raise RuntimeError("Identificador do teste inválido.")
    return state


def write_state(state):
    temp = BASE / "state.json.tmp"
    temp.write_text(json.dumps(state, indent=2) + "\n")
    temp.replace(BASE / "state.json")


def log_dir(state):
    return LOG_ROOT / state["id"]


def event(state, name):
    with (log_dir(state) / "events.jsonl").open("a") as handle:
        handle.write(json.dumps({"event": name, "boot_id": boot_id(),
                                 "uptime_s": time.clock_gettime(time.CLOCK_BOOTTIME),
                                 "utc": datetime.datetime.now(datetime.timezone.utc).isoformat()}) + "\n")


def check_artifacts():
    for path, content in unit_files().items():
        if path.is_symlink() or (path.exists() and path.read_text() != content):
            raise RuntimeError(f"Arquivo mudou; preservar e revisar antes de remover: {path}")


def snapshot():
    """Somente campos de estado; nenhuma configuração ou mensagem bruta."""
    data = {"boot_id": boot_id(), "uptime_s": time.clock_gettime(time.CLOCK_BOOTTIME),
            "utc": datetime.datetime.now(datetime.timezone.utc).isoformat()}
    result = run(["systemctl", "show", WPA, "-p", "ActiveState", "-p", "SubState",
                  "-p", "MainPID", "-p", "NRestarts", "-p", "ActiveEnterTimestampMonotonic"],
                 check=False, timeout=3)
    data["service"] = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    result = run(["/usr/sbin/wpa_cli", "-p", str(CONTROL), "-i", "wlan0", "status"],
                 check=False, timeout=3)
    allowed = {"wpa_state", "ip_address", "bssid", "freq"}
    data["wpa"] = dict(line.split("=", 1) for line in result.stdout.splitlines()
                       if line.partition("=")[0] in allowed)
    for iface in ("eth0", "wlan0"):
        carrier = Path(f"/sys/class/net/{iface}/carrier")
        try:
            data[f"{iface}_carrier"] = carrier.read_text().strip()
        except OSError:
            data[f"{iface}_carrier"] = "unavailable"
    try:
        data["net_brightness"] = Path("/sys/class/leds/btv:status:net/brightness").read_text().strip()
    except OSError:
        data["net_brightness"] = "unavailable"
    for family in ("-4", "-6"):
        result = run(["ip", "-j", family, "route", "show", "default"], check=False, timeout=3)
        try:
            data[f"routes{family}"] = [{key: row[key] for key in ("dev", "gateway", "metric")
                                       if key in row} for row in json.loads(result.stdout)]
        except (ValueError, TypeError):
            data[f"routes{family}"] = []
    return data


def report(state, name):
    result = run(["/usr/bin/python3", str(BASE / "wifi_diag.py")], check=False)
    if result.returncode:
        raise RuntimeError("A coleta filtrada falhou; não foi salvo relatório parcial.")
    (log_dir(state) / name).write_text(result.stdout)


def prepare():
    if not sys.stdin.isatty():
        raise RuntimeError("Use um terminal interativo para fornecer a senha oculta.")
    files = unit_files()
    if BASE.exists() or BASE.is_symlink():
        raise RuntimeError("Já existe um teste. Restaure e execute cleanup antes de repetir.")
    if any(path.exists() or path.is_symlink() for path in files):
        raise RuntimeError("Um arquivo reservado ao teste já existe; nada será sobrescrito.")
    if Path("/run/btv-hotspot-test").exists():
        raise RuntimeError("Restaure primeiro o teste temporário anterior.")
    if run(["systemctl", "show", WPA, "-p", "DropInPaths", "--value"]).stdout.strip():
        raise RuntimeError("Já há drop-ins no serviço Wi-Fi; revisar antes de preparar o boot.")
    if run(["systemctl", "is-enabled", WPA], check=False).stdout.strip() != "enabled":
        raise RuntimeError("O serviço Wi-Fi precisa estar habilitado permanentemente no boot.")
    if run(["systemctl", "is-active", WPA], check=False).returncode:
        raise RuntimeError("O serviço Wi-Fi original precisa estar ativo antes da preparação.")
    if run(["systemctl", "show", WPA, "-p", "Type", "--value"]).stdout.strip() != "simple":
        raise RuntimeError("Tipo do serviço diferente do inspecionado; revisar antes de continuar.")
    if run(["cat", "/sys/class/net/eth0/carrier"]).stdout.strip() != "1":
        raise RuntimeError("Conecte Ethernet e confirme SSH por .4 antes de preparar o teste.")
    if not run(["ip", "-4", "-o", "address", "show", "dev", "eth0", "scope", "global"]).stdout.strip():
        raise RuntimeError("Ethernet ainda não possui IPv4.")
    for name in ("wifi_hotspot_test.py", "wifi_diag.py"):
        if not Path(__file__).with_name(name).is_file():
            raise RuntimeError(f"Transfira também o arquivo {name} para o mesmo diretório.")
    for unit in (OBSERVER, RESTORE, TIMER):
        if run(["systemctl", "show", unit, "-p", "LoadState", "--value"], check=False).stdout.strip() not in {"", "not-found"}:
            raise RuntimeError(f"Unidade preexistente: {unit}")
    print("O perfil só será usado no PRÓXIMO início do serviço/boot. Não haverá reboot automático.")
    print("Mantenha Ethernet conectada. Hotspot: nome exclusivo, 2,4 GHz e WPA2-Personal.")
    ssid = input("Nome exato do hotspot: ")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            password = getpass.getpass("Senha do hotspot (oculta): ")
        except getpass.GetPassWarning as error:
            raise RuntimeError("Não é possível ocultar a senha neste terminal.") from error
    config = make_config(ssid, password, CONTROL)
    del password
    os.umask(0o077)
    BASE.mkdir(mode=0o700)
    (BASE / "marker").write_text(MARKER)
    state = {"id": uuid.uuid4().hex, "prepared_boot": boot_id(), "phase": "prepared"}
    write_state(state)
    log_dir(state).mkdir(parents=True, mode=0o700)
    created = []
    try:
        for name in ("wifi_boot_test.py", "wifi_hotspot_test.py", "wifi_diag.py"):
            shutil.copyfile(Path(__file__).with_name(name), BASE / name)
        (BASE / "hotspot.conf").write_text(config)
        del config
        report(state, "before-prepare.txt")
        for path, content in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x") as handle:
                created.append(path)
                handle.write(content)
        run(["systemctl", "daemon-reload"])
        run(["systemctl", "enable", OBSERVER, TIMER])  # deliberadamente sem --now
        effective = run(["systemctl", "show", WPA, "-p", "ExecStart", "--value"]).stdout
        if f"-c{BASE}/hotspot.conf" not in effective:
            raise RuntimeError("O drop-in não foi aplicado à definição do serviço.")
        event(state, "prepared-no-reboot")
    except BaseException:
        # O processo original não foi interrompido: desfazer instalação sem restart.
        run(["systemctl", "disable", OBSERVER, TIMER], check=False)
        for path in created:
            path.unlink(missing_ok=True)
        run(["systemctl", "daemon-reload"], check=False)
        shutil.rmtree(BASE)
        raise
    print("Preparação concluída; Wi-Fi atual não foi reiniciado.")
    print("Desligue o hotspot e então reinicie manualmente a box quando estiver pronto.")
    print("Restauração automática: aproximadamente 20 minutos desde o próximo boot.")
    print(f"Reversão: sudo python3 {BASE}/wifi_boot_test.py restore")
    print(f"Relatórios: {log_dir(state)}")


def observe():
    state = read_state()
    if boot_id() == state["prepared_boot"] or state["phase"] == "restored":
        return
    event(state, "observer-start")
    # Um processo de leitura, sem restart/reconnect. Limite local independente do timer.
    while time.clock_gettime(time.CLOCK_BOOTTIME) < 21 * 60:
        try:
            data = snapshot()
        except RuntimeError:
            data = {"boot_id": boot_id(), "uptime_s": time.clock_gettime(time.CLOCK_BOOTTIME),
                    "sample_error": True}
        with (log_dir(state) / "samples.jsonl").open("a") as handle:
            handle.write(json.dumps(data) + "\n")
        time.sleep(5)


def test_process_running():
    pid = run(["systemctl", "show", WPA, "-p", "MainPID", "--value"]).stdout.strip()
    if not pid.isdigit() or pid == "0":
        return False
    try:
        args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except FileNotFoundError:
        return False
    return f"-c{BASE}/hotspot.conf".encode() in args


def restore(automatic=False):
    state = read_state()
    if state["phase"] == "restored":
        print("Teste já restaurado. Relatórios:", log_dir(state))
        return
    if automatic and boot_id() == state["prepared_boot"]:
        print("Ainda no boot da preparação; nenhuma restauração automática executada.")
        return
    check_artifacts()
    after_reboot = boot_id() != state["prepared_boot"]
    must_restart = after_reboot or test_process_running()
    event(state, "auto-restore" if automatic else "manual-restore")
    if after_reboot:
        # Uma coleta indisponível não deve bloquear a recuperação da rede.
        try:
            report(state, "before-restore.txt")
        except RuntimeError:
            event(state, "report-unavailable")
    dropin = next(iter(unit_files()))
    dropin.unlink(missing_ok=True)
    run(["systemctl", "daemon-reload"])
    if must_restart:
        run(["systemctl", "restart", WPA])
    # Em caso de falha acima, manter serviços e credenciais para nova tentativa.
    run(["systemctl", "stop", OBSERVER], check=False)
    run(["systemctl", "disable", "--now", TIMER], check=False)
    run(["systemctl", "disable", OBSERVER], check=False)
    for path in unit_files():
        path.unlink(missing_ok=True)
    run(["systemctl", "daemon-reload"])
    (BASE / "hotspot.conf").unlink(missing_ok=True)
    state["phase"] = "restored"
    write_state(state)
    event(state, "restored")
    print("Perfil original restaurado; credencial do hotspot removida.")
    print("Relatórios preservados em:", log_dir(state))


def status():
    state = read_state()
    phase = state["phase"]
    if phase == "prepared" and boot_id() != state["prepared_boot"]:
        phase = "boot-test-active"
    print("Fase:", phase)
    print("Boot mudou:", boot_id() != state["prepared_boot"])
    print("Relatórios:", log_dir(state))
    print(json.dumps(snapshot(), indent=2))
    print(run(["systemctl", "show", TIMER, "-p", "ActiveState", "-p", "NextElapseUSecMonotonic"],
              check=False).stdout.strip())


def collect():
    state = read_state()
    name = f"report-{boot_id()}-{int(time.clock_gettime(time.CLOCK_BOOTTIME))}.txt"
    report(state, name)
    print("Relatório filtrado:", log_dir(state) / name)


def export():
    state = read_state()
    print("BTV hotspot boot test — exportação filtrada")
    print(json.dumps(state, indent=2))
    for path in sorted(log_dir(state).iterdir()):
        if path.name in {"before-prepare.txt", "before-restore.txt", "events.jsonl", "samples.jsonl"} or (
                path.name.startswith("report-") and path.suffix == ".txt"):
            print(f"\n### {path.name}\n")
            print(path.read_text())


def cleanup():
    state = read_state()
    if state["phase"] != "restored":
        raise RuntimeError("Execute restore antes de cleanup.")
    if any(path.exists() or path.is_symlink() for path in unit_files()):
        raise RuntimeError("Ainda há arquivos do teste no systemd; revisar antes da limpeza.")
    print("Removendo apenas ferramentas/estado do teste. Logs preservados em:", log_dir(state))
    shutil.rmtree(BASE)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "status", "mark-hotspot-on", "collect", "export",
                                         "restore", "cleanup", "observe", "auto-restore"))
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("execute com sudo")
    os.umask(0o077)
    # O observador é somente leitura de estado e não participa do lock de operações.
    try:
        if args.action in {"observe", "status", "collect", "export", "mark-hotspot-on"}:
            if args.action == "mark-hotspot-on":
                event(read_state(), "user-about-to-enable-hotspot")
                print("Instante registrado. Ligue o hotspot agora.")
            else:
                {"observe": observe, "status": status, "collect": collect, "export": export}[args.action]()
        else:
            with LOCK.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                {"prepare": prepare, "restore": restore, "cleanup": cleanup,
                 "auto-restore": lambda: restore(automatic=True)}[args.action]()
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error))


if __name__ == "__main__":
    main()
