#!/usr/bin/env python3
"""Instala NET com backup e rollback em 15 min; confirmar exige monitor verde."""

import argparse
import base64
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid


ROOT = Path("/")
UNIT = "net-led.service"
ARMBIAN = "armbian-led-state.service"
HOOKS = [f"etc/networkd-dispatcher/{state}.d/10-net-led"
         for state in ("carrier", "no-carrier", "off", "routable")]
ASSETS = {"etc/systemd/system/net-led.service": 0o644,
          "usr/local/lib/btv-net-led/monitor.py": 0o755,
          "etc/btv-net-led.json": 0o644}
LEGACY = ["usr/local/bin/update-net-led.sh", *HOOKS]
STATE_FILE = "etc/armbian-leds.conf"
TARGETS = [*ASSETS, *LEGACY, STATE_FILE]


def path(rel):
    return ROOT / rel


def run(args, check=True):
    result = subprocess.run(args, text=True, capture_output=True, timeout=60)
    if check and result.returncode:
        raise RuntimeError(f"Falhou: {' '.join(map(str, args))} (código {result.returncode})")
    return result


def digest(data):
    return hashlib.sha256(data).hexdigest()


def snapshot(file):
    if not file.exists() and not file.is_symlink():
        return {"type": "absent"}
    stat = file.lstat()
    record = {"mode": stat.st_mode & 0o777, "uid": stat.st_uid, "gid": stat.st_gid}
    if file.is_symlink():
        record.update(type="symlink", target=str(file.readlink()))
    elif file.is_file():
        content = file.read_bytes()
        record.update(type="file", data=base64.b64encode(content).decode(), sha256=digest(content))
    else:
        raise RuntimeError(f"Esperado arquivo ou link: {file}")
    return record


def fingerprint(record):
    return {key: value for key, value in record.items() if key != "data"}


def write_file(file, data, mode, uid=None, gid=None):
    uid = os.geteuid() if uid is None else uid
    gid = os.getegid() if gid is None else gid
    file.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".btv-net-led-", dir=file.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            os.fchmod(handle.fileno(), mode)
            os.fchown(handle.fileno(), uid, gid)
        os.replace(temporary, file)
    finally:
        Path(temporary).unlink(missing_ok=True)


def save_manifest(backup, manifest):
    write_file(backup / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode(), 0o600,
               os.geteuid(), os.getegid())


def load_manifest(backup):
    backup = backup.resolve()
    parent = path("var/backups/btv-net-led").resolve()
    if backup.parent != parent or backup.is_symlink() or not backup.is_dir():
        raise RuntimeError("Backup fora do diretório reservado.")
    if backup.stat().st_uid != os.geteuid() or backup.stat().st_mode & 0o077:
        raise RuntimeError("Backup com permissões/proprietário inesperados.")
    manifest = json.loads((backup / "manifest.json").read_text())
    if manifest.get("version") != 1 or set(manifest.get("original", {})) != set(TARGETS):
        raise RuntimeError("Manifesto incompatível.")
    return backup, manifest


def clean_armbian_state(text):
    """Descarta estado legado dos BTV (serviços próprios), preserva outros LEDs."""
    result, section, skip = [], None, False
    managed = {"/sys/class/leds/btv:status:net", "/sys/class/leds/btv:status:sys"}
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            if not section.startswith("/sys/class/leds/"):
                raise RuntimeError("Seção inesperada no estado Armbian; revisar arquivo.")
            skip = section in managed
            if not skip:
                result.append(raw)
        elif skip:
            continue
        elif not line or line.startswith("#"):
            result.append(raw)
        else:
            key, sep, value = line.partition("=")
            if section is None or not sep or not key.strip():
                raise RuntimeError("Estado Armbian malformado; revisar antes de instalar.")
            if value.strip():
                result.append(raw)
    return "\n".join(result).strip() + "\n"


def service_value(unit, field):
    return run(["systemctl", "show", unit, "-p", field, "--value"]).stdout.strip()


def preflight(source):
    # Primeiro rollout exige equivalência com o legado revisado, sem sobrescrever drift.
    reference = source / "docs/references/net-led-legacy/system"
    for rel in ("etc/systemd/system/net-led.service", *LEGACY):
        current, expected = path(rel), reference / rel
        if not current.is_file() or not expected.is_file() or current.read_bytes() != expected.read_bytes():
            raise RuntimeError(f"Divergência no legado: /{rel}; comparar antes de aplicar.")
    for rel in ("usr/local/lib/btv-net-led/monitor.py", "etc/btv-net-led.json"):
        if path(rel).exists() or path(rel).is_symlink():
            raise RuntimeError(f"Já existe /{rel}; não será sobrescrito sem revisão.")
    for rel in ASSETS:
        if not (source / "system" / rel).is_file():
            raise RuntimeError(f"Arquivo de instalação ausente: {rel}")
    if service_value(UNIT, "DropInPaths"):
        raise RuntimeError("Há drop-ins do NET; revisar antes de substituir a unidade.")
    if not path("sys/class/leds/btv:status:net/brightness").exists():
        raise RuntimeError("LED NET esperado não foi encontrado.")
    if path(STATE_FILE).exists():
        clean_armbian_state(path(STATE_FILE).read_text())
    return {rel: digest((source / "system" / rel).read_bytes()) for rel in ASSETS}


def apply(source):
    assets = preflight(source)
    backups = path("var/backups/btv-net-led")
    backups.mkdir(parents=True, mode=0o700, exist_ok=True)
    latest = backups / "latest"
    if latest.exists():
        _, previous = load_manifest(latest)
        if previous["phase"] not in {"rolled_back", "confirmed"}:
            raise RuntimeError("Instalação anterior ainda pendente; confirmar ou reverter antes.")
    identity = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    backup = backups / identity
    backup.mkdir(mode=0o700)
    manifest = {"version": 1, "phase": "applying", "guard": f"btv-net-led-rollback-{identity}",
                "original": {rel: snapshot(path(rel)) for rel in TARGETS}, "assets": assets,
                "net_enabled": run(["systemctl", "is-enabled", UNIT], check=False).stdout.strip(),
                "net_active": service_value(UNIT, "ActiveState") == "active",
                "armbian_active": service_value(ARMBIAN, "ActiveState") == "active"}
    if manifest["net_enabled"] not in {"enabled", "disabled"}:
        raise RuntimeError("Estado de habilitação do NET exige revisão antes de instalar.")
    save_manifest(backup, manifest)
    shutil.copyfile(Path(__file__), backup / "installer.py")
    os.chmod(backup / "installer.py", 0o700)
    latest.unlink(missing_ok=True)
    latest.symlink_to(identity)
    guard = manifest["guard"]
    try:
        run(["systemd-run", f"--unit={guard}", "--on-active=15min", "--collect",
             "--property=Type=oneshot", "--property=Restart=on-failure", "--property=RestartSec=30s",
             "/usr/bin/python3", str(backup / "installer.py"), "rollback", "--backup", str(backup), "--automatic"])
        run(["systemctl", "stop", UNIT])
        for rel in LEGACY:
            path(rel).unlink()
        for rel, mode in ASSETS.items():
            write_file(path(rel), (source / "system" / rel).read_bytes(), mode)
        if path(STATE_FILE).exists():
            record = manifest["original"][STATE_FILE]
            write_file(path(STATE_FILE), clean_armbian_state(path(STATE_FILE).read_text()).encode(),
                       record["mode"], record["uid"], record["gid"])
        run(["systemctl", "daemon-reload"])
        if not manifest["armbian_active"]:
            # O arquivo limpo não tem SYS/NET: não sobrescrever seus estados físicos.
            run(["systemctl", "start", ARMBIAN])
        run(["systemctl", "enable", UNIT])
        run(["systemctl", "start", UNIT])
        manifest["applied"] = {rel: fingerprint(snapshot(path(rel))) for rel in TARGETS}
        manifest["phase"] = "applied"
        save_manifest(backup, manifest)
    except BaseException:
        print("Instalação interrompida; restaurando os arquivos anteriores.", flush=True)
        rollback(backup)
        raise
    print("Instalado, aguardando validação. Rollback automático em 15 minutos.")
    print("Não reinicie a box antes de confirmar ou reverter: o guard é transitório.")
    print("Backup:", backup)
    print(f"Confirmar: sudo python3 {backup}/installer.py confirm --backup {backup}")
    print(f"Reverter: sudo python3 {backup}/installer.py rollback --backup {backup}")


def restore_record(file, record):
    if record["type"] == "file":
        data = base64.b64decode(record["data"], validate=True)
        if digest(data) != record["sha256"]:
            raise RuntimeError("Backup com hash inválido; recuperação interrompida.")
        write_file(file, data, record["mode"], record["uid"], record["gid"])
    elif record["type"] == "symlink":
        file.unlink(missing_ok=True)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.symlink_to(record["target"])
        os.chown(file, record["uid"], record["gid"], follow_symlinks=False)
    elif record["type"] == "absent":
        file.unlink(missing_ok=True)
    else:
        raise RuntimeError("Tipo de backup desconhecido.")


def rollback(backup, automatic=False):
    backup, manifest = load_manifest(backup)
    if manifest["phase"] == "rolled_back" or (automatic and manifest["phase"] == "confirmed"):
        return
    for rel, expected in manifest.get("applied", {}).items():
        # O arquivo Armbian é um estado dinâmico: a reversão restaura seu snapshot.
        if rel != STATE_FILE and fingerprint(snapshot(path(rel))) != expected:
            raise RuntimeError(f"Arquivo alterado após instalar: /{rel}; preservar e revisar antes de reverter.")
    run(["systemctl", "stop", UNIT], check=False)
    if not manifest["armbian_active"]:
        run(["systemctl", "stop", ARMBIAN], check=False)
    for rel, record in manifest["original"].items():
        restore_record(path(rel), record)
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable" if manifest["net_enabled"] == "enabled" else "disable", UNIT])
    if manifest["net_active"]:
        run(["systemctl", "start", UNIT])
    manifest["phase"] = "rolled_back"
    save_manifest(backup, manifest)
    run(["systemctl", "stop", manifest["guard"] + ".timer"], check=False)
    print("Arquivos, hooks e configuração anteriores restaurados. Backup:", backup)


def confirm(backup):
    backup, manifest = load_manifest(backup)
    if manifest["phase"] != "applied":
        raise RuntimeError("Instalação não está aguardando confirmação.")
    for rel, expected in manifest["applied"].items():
        if rel != STATE_FILE and fingerprint(snapshot(path(rel))) != expected:
            raise RuntimeError(f"Arquivo alterado antes da confirmação: /{rel}")
    status = json.loads(path("run/btv-net-led/status.json").read_text())
    age = time.monotonic() - status.get("checked_monotonic", 0)
    if (service_value(UNIT, "ActiveState") != "active" or status.get("phase") != "ready"
            or not status.get("healthy") or not 0 <= age <= 15):
        raise RuntimeError("Monitor ainda não confirmou prontidão recente; aguarde ou reverta.")
    manifest["phase"] = "confirmed"
    save_manifest(backup, manifest)
    run(["systemctl", "stop", manifest["guard"] + ".timer"], check=False)
    print("Instalação confirmada; rollback automático cancelado. Backup preservado:", backup)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "apply", "confirm", "rollback"))
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--backup", type=Path, default=path("var/backups/btv-net-led/latest"))
    parser.add_argument("--automatic", action="store_true")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("execute com sudo")
    os.umask(0o077)
    lock_path = path("run/lock/btv-net-led-install.lock")
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "check":
            print(json.dumps(preflight(args.source), indent=2))
        elif args.action == "apply":
            apply(args.source)
        elif args.action == "confirm":
            confirm(args.backup)
        else:
            rollback(args.backup, args.automatic)
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        raise SystemExit(str(error))
