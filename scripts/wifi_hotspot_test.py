#!/usr/bin/env python3
"""Perfil WPA2 temporário, isolado em /run, com restauração em 20 minutos."""

import argparse
import getpass
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import warnings


RUNTIME = Path("/run/btv-hotspot-test")
DROPIN = Path("/run/systemd/system/wpa_supplicant@wlan0.service.d/90-btv-hotspot-test.conf")
UNIT = "wpa_supplicant@wlan0.service"
TIMER = "btv-hotspot-restore"
CONFIG = RUNTIME / "wpa.conf"
MARKER = "btv-hotspot-test-v1\n"
OVERRIDE = ("[Service]\nExecStart=\n"
            f"ExecStart=/usr/sbin/wpa_supplicant -c{CONFIG} -iwlan0\n")


def run(args, check=True):
    try:
        result = subprocess.run(args, text=True, capture_output=True, timeout=45)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"Comando indisponível ou expirou: {args[0]}") from error
    if check and result.returncode != 0:
        # Não repassar saída bruta; o comando pode relatar dados de configuração.
        raise RuntimeError(f"Falhou: {' '.join(args)} (código {result.returncode})")
    return result


def make_config(ssid, password, control_dir=None):
    ssid_bytes = ssid.encode("utf-8")
    if not 1 <= len(ssid_bytes) <= 32:
        raise ValueError("O nome do hotspot precisa ter entre 1 e 32 bytes UTF-8.")
    if not 8 <= len(password) <= 63 or not all(32 <= ord(c) <= 126 for c in password):
        raise ValueError("Use senha WPA2 com 8 a 63 caracteres ASCII imprimíveis.")
    psk = hashlib.pbkdf2_hmac("sha1", password.encode("ascii"), ssid_bytes, 4096, 32).hex()
    control_dir = RUNTIME / "ctrl" if control_dir is None else control_dir
    return (f"ctrl_interface={control_dir}\nupdate_config=0\nap_scan=1\n"
            "network={\n"
            f"    ssid={ssid_bytes.hex()}\n    psk={psk}\n"
            "    key_mgmt=WPA-PSK\n}\n")


def check_owned_runtime():
    if RUNTIME.is_symlink() or not RUNTIME.is_dir():
        raise RuntimeError("Diretório temporário esperado não encontrado.")
    if RUNTIME.stat().st_uid != os.geteuid() or RUNTIME.stat().st_mode & 0o077:
        raise RuntimeError("Diretório temporário sem propriedade/permissões esperadas.")
    if (RUNTIME / "marker").read_text() != MARKER:
        raise RuntimeError("Diretório temporário não pertence a este teste.")


def restore():
    check_owned_runtime()
    if DROPIN.exists() or DROPIN.is_symlink():
        if DROPIN.is_symlink() or DROPIN.read_text() != OVERRIDE:
            raise RuntimeError("Drop-in mudou; restauração interrompida para preservar alterações.")
        DROPIN.unlink()
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "restart", UNIT])
    run(["systemctl", "stop", f"{TIMER}.timer"], check=False)
    # Só apagar credenciais e cópia do helper depois que a restauração tiver sucesso.
    shutil.rmtree(RUNTIME)
    print("Perfil original restaurado. Aguarde associação e DHCP do Wi-Fi doméstico.")


def start():
    if not sys.stdin.isatty():
        raise RuntimeError("Execute start em um terminal interativo para digitar a senha oculta.")
    if RUNTIME.exists() or RUNTIME.is_symlink() or DROPIN.exists() or DROPIN.is_symlink():
        raise RuntimeError("Já existe um teste ou drop-in; restaure antes de começar outro.")
    for suffix in ("timer", "service"):
        state = run(["systemctl", "show", f"{TIMER}.{suffix}", "-p", "LoadState", "--value"],
                    check=False).stdout.strip()
        if state not in {"", "not-found"}:
            raise RuntimeError("A unidade de restauração anterior ainda existe; aguarde sua conclusão.")
    if run(["cat", "/sys/class/net/eth0/carrier"]).stdout.strip() != "1":
        raise RuntimeError("Conecte o cabo antes do teste; Ethernet está sem carrier.")
    address = run(["ip", "-4", "-o", "address", "show", "dev", "eth0", "scope", "global"]).stdout
    if not address.strip():
        raise RuntimeError("Ethernet ainda não tem IPv4; confirme acesso por cabo antes do teste.")
    if run(["systemctl", "is-active", UNIT], check=False).returncode != 0:
        raise RuntimeError("O serviço Wi-Fi deve estar ativo antes do teste para preservar seu estado.")
    if run(["systemctl", "show", UNIT, "-p", "Type", "--value"]).stdout.strip() != "simple":
        raise RuntimeError("Tipo do serviço diferente do inspecionado; revisar antes do teste.")
    print("Use uma sessão SSH pelo IP Ethernet 192.168.15.4 e mantenha o cabo conectado.")
    print("Configure o telefone em 2,4 GHz / WPA2-Personal e DESLIGUE o hotspot agora.")
    ssid = input("Nome exato do hotspot: ")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            password = getpass.getpass("Senha do hotspot (não aparece na tela): ")
        except getpass.GetPassWarning as error:
            raise RuntimeError("Não foi possível ocultar a senha neste terminal; teste cancelado.") from error
    config = make_config(ssid, password)
    del password
    input("Com o hotspot DESLIGADO, pressione Enter para iniciar o teste: ")
    os.umask(0o077)
    RUNTIME.mkdir(mode=0o700)
    try:
        (RUNTIME / "marker").write_text(MARKER)
        CONFIG.write_text(config)
        del config
        # Cópia root-owned permite recuperação mesmo se o arquivo enviado for removido.
        shutil.copyfile(Path(__file__).resolve(), RUNTIME / "control.py")
        run(["systemd-run", f"--unit={TIMER}", "--on-active=20min", "--collect",
             "/usr/bin/python3", str(RUNTIME / "control.py"), "restore"])
        DROPIN.parent.mkdir(parents=True, exist_ok=True)
        with DROPIN.open("x") as handle:
            handle.write(OVERRIDE)
        run(["systemctl", "daemon-reload"])
        effective = run(["systemctl", "show", UNIT, "-p", "ExecStart", "--value"]).stdout
        if f"-c{CONFIG}" not in effective:
            raise RuntimeError("Outro drop-in sobrepõe o teste; restaurando sem continuar.")
        run(["systemctl", "restart", UNIT])
    except BaseException:
        print("Preparação interrompida; tentando restaurar o perfil original.", file=sys.stderr)
        restore()
        raise
    print("Teste ativo. O serviço foi reiniciado usando APENAS o perfil do hotspot.")
    print("Aguarde 2 minutos, ligue o hotspot e acompanhe status, sem reconectar manualmente.")
    print("Restauração automática do perfil doméstico: 20 minutos após a preparação.")
    print(f"Restauração antecipada: sudo python3 {RUNTIME}/control.py restore")


def status():
    print("UTC:", run(["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"]).stdout.strip())
    print(run(["systemctl", "show", UNIT, "-p", "ActiveState", "-p", "MainPID",
               "-p", "NRestarts"]).stdout.strip())
    test_active = RUNTIME.exists() and DROPIN.exists()
    print("Perfil:", "teste hotspot" if test_active else "original (sem drop-in do teste)")
    socket = str(RUNTIME / "ctrl") if test_active else "/run/wpa_supplicant"
    result = run(["/usr/sbin/wpa_cli", "-p", socket, "-i", "wlan0", "status"], check=False)
    fields = [line for line in result.stdout.splitlines()
              if line.partition("=")[0] in {"wpa_state", "ip_address", "freq", "bssid"}]
    print("\n".join(fields) if fields else "[sem resposta de estado do wpa_supplicant]")
    print(run(["ip", "-br", "address", "show", "dev", "wlan0"]).stdout.strip())
    print(run(["ip", "-4", "route", "show", "dev", "wlan0"]).stdout.strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "status", "restore"))
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("execute com sudo")
    try:
        {"start": start, "status": status, "restore": restore}[args.action]()
    except (RuntimeError, ValueError, OSError) as error:
        raise SystemExit(str(error))


if __name__ == "__main__":
    main()
