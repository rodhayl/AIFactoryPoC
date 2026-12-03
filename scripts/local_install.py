#!/usr/bin/env python3
"""Linux source-distribution installer. Never manages services, identities or data."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import platform
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import uuid
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / ".aio-runtime"
MARKER = ROOT / ".aio-install.json"
LOCK = ROOT / ".aio-runtime.lock"  # retained on uninstall: never unlink a live lock inode
SCHEMA = "aiorchestrator-local-install/1"
UV_VERSION = "0.13.6"
# Official PyPI wheels and SHA256, verified against release metadata 2026-11-16.
# Extract only the uv binary, never execute downloaded installer scripts or pip globally.
UV_WHEELS = {
    "x86_64-gnu": ("https://files.pythonhosted.org/packages/5c/43/0688ff5142934238f2812e348f4a24e09b57d48bfb38dd8f850325a0d9de/uv-0.13.6-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl", "22759b8895e1103578de6fb4cd27e94b4399d021023378d29f01333717751fba"),
    "x86_64-musl": ("https://files.pythonhosted.org/packages/3a/10/7a4c287b1d377353c939f451881529528c78815d57f36097a6607187ab1a/uv-0.13.6-py3-none-musllinux_1_1_x86_64.whl", "d1efed1d15102ffdbf5e0fd49a440643dda2d921a2ad856792ae42ccd43c253f"),
    "aarch64": ("https://files.pythonhosted.org/packages/05/3b/f78583af6504f1270da95fd0d0935e381f58330c007260f450e81a1e5e1b/uv-0.13.6-py3-none-manylinux_2_17_aarch64.manylinux2014_aarch64.musllinux_1_1_aarch64.whl", "7ec5486476d67a4214c460b5492393ee2300d84e1de17b293100a019b413568b"),
}
ENV_NAME = re.compile(r"env-[a-f0-9]{32}\Z")
FIXED_DIRS = {"bootstrap", "cache", "python"}


class InstallError(Exception):
    pass


def plain(path, directory=False):
    """Refuse redirected paths before any destructive or executable operation."""
    if path.is_symlink():
        raise InstallError(f"No se admite un enlace simbólico: {path}")
    if path.exists() and (path.is_dir() if directory else path.is_file()):
        return
    raise InstallError(f"No es {'directorio' if directory else 'archivo'} regular: {path}")


def read_state():
    if not MARKER.exists() and not MARKER.is_symlink():
        if RUNTIME.exists() or RUNTIME.is_symlink():
            raise InstallError("Runtime sin manifiesto de propiedad; no se ha adoptado ni borrado.")
        return None
    plain(MARKER)
    try:
        state = json.loads(MARKER.read_text())
        valid = (state["schema"] == SCHEMA and state["root"] == str(ROOT)
                 and isinstance(state["owned"], list)
                 and len(state["owned"]) == len(set(state["owned"]))
                 and all(isinstance(n, str) and (n in FIXED_DIRS or ENV_NAME.fullmatch(n))
                         for n in state["owned"])
                 and (state["active"] is None or
                      (ENV_NAME.fullmatch(state["active"]) and state["active"] in state["owned"])))
    except (OSError, ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        raise InstallError("Runtime ajeno, trasladado o manifiesto inválido; no se ha adoptado ni borrado.")
    if RUNTIME.exists() or RUNTIME.is_symlink():
        plain(RUNTIME, True)
        if set(p.name for p in RUNTIME.iterdir()) - set(state["owned"]):
            raise InstallError("Hay archivos no gestionados en .aio-runtime; consérvalos fuera antes de continuar.")
    for name in state["owned"]:
        p = RUNTIME / name
        if p.exists() or p.is_symlink():
            plain(p, True)
    return state


def save_state(state):
    # The journal lives outside the disposable runtime. Crashes before mkdir or
    # after rmdir retain ownership. Orphan staging manifests never block readback.
    tmp = ROOT / (".aio-install-next-" + uuid.uuid4().hex)
    try:
        with tmp.open("x", encoding="utf-8") as f:
            json.dump(state, f, sort_keys=True, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, MARKER)
        fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if tmp.exists():
            tmp.unlink()


@contextmanager
def held_lock(shared=False):
    # Validate ownership first; even a rejected foreign runtime gets no lock file.
    read_state()
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    fd = os.open(LOCK, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
            raise InstallError("El lock no es un archivo propio regular.")
        try:
            fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InstallError("AIOrchestrator o su instalador están en uso; detén sólo la instancia propia antes de continuar.") from None
        yield fd
    finally:
        os.close(fd)


def clean_env():
    result = {k: v for k, v in os.environ.items()
              if not k.startswith(("UV_", "PIP_", "PYTHON")) and k != "VIRTUAL_ENV"}
    result.update(UV_CACHE_DIR=str(RUNTIME / "cache"),
                  UV_PYTHON_INSTALL_DIR=str(RUNTIME / "python"),
                  UV_PYTHON_BIN_DIR=str(RUNTIME / "python" / "bin"),
                  UV_LINK_MODE="copy", PYTHONDONTWRITEBYTECODE="1",
                  PIP_CONFIG_FILE=os.devnull)
    return result


def command(argv, env=None, capture=False):
    result = subprocess.run([str(x) for x in argv], cwd=ROOT, env=env or clean_env(),
                            text=True, capture_output=capture)
    if result.returncode:
        if capture and result.stderr:
            print(result.stderr, file=sys.stderr)
        raise InstallError(f"Falló {Path(str(argv[0])).name} (código {result.returncode}); se conserva la instalación anterior.")
    return result.stdout if capture else None


def fingerprint():
    digest = hashlib.sha256()
    for name in ("pyproject.toml", "uv.lock"):
        plain(ROOT / name)
        digest.update(name.encode() + b"\0" + (ROOT / name).read_bytes())
    return digest.hexdigest()


def own(state, name):
    if name not in state["owned"]:
        state["owned"].append(name)
        save_state(state)  # intent precedes directory creation; crash is recoverable
    path = RUNTIME / name
    if path.exists() or path.is_symlink():
        plain(path, True)
    return path


def uv_tool(state, offline):
    candidate = shutil.which("uv")
    if candidate:
        result = subprocess.run([candidate, "--version"], capture_output=True, text=True)
        if result.returncode == 0 and result.stdout.split()[:2] == ["uv", UV_VERSION]:
            return Path(candidate)
    bootstrap = own(state, "bootstrap")
    bootstrap.mkdir(exist_ok=True)
    uv = bootstrap / "uv"
    if uv.exists() or uv.is_symlink():
        plain(uv)
        result = subprocess.run([str(uv), "--version"], capture_output=True, text=True)
        if result.returncode == 0 and result.stdout.split()[:2] == ["uv", UV_VERSION]:
            return uv
    if offline:
        raise InstallError(f"Sin red hace falta uv {UV_VERSION} ya instalado; no se descargó nada.")
    arch = platform.machine().lower()
    key = ("x86_64-gnu" if platform.libc_ver()[0] == "glibc" else "x86_64-musl") if arch == "x86_64" else arch
    if key not in UV_WHEELS:
        raise InstallError(f"Bootstrap automático no disponible para {arch}; instala uv {UV_VERSION} desde su fuente oficial y repite.")
    url, expected = UV_WHEELS[key]
    wheel = bootstrap / ("download-" + uuid.uuid4().hex + ".whl")
    binary = bootstrap / ("uv-next-" + uuid.uuid4().hex)
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(url, timeout=60) as response, wheel.open("xb") as output:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
                output.write(chunk)
        if digest.hexdigest() != expected:
            raise InstallError("El wheel uv descargado no coincide con el SHA256 oficial fijado; no se ejecutó.")
        with zipfile.ZipFile(wheel) as archive:
            member = f"uv-{UV_VERSION}.data/scripts/uv"
            if archive.namelist().count(member) != 1:
                raise InstallError("Wheel uv inválido; no se ejecutó.")
            with archive.open(member) as source, binary.open("xb") as output:
                shutil.copyfileobj(source, output)
                output.flush()
                os.fsync(output.fileno())
        binary.chmod(0o755)
        os.replace(binary, uv)
    finally:
        for temporary in (wheel, binary):
            if temporary.exists():
                temporary.unlink()
    result = subprocess.run([str(uv), "--version"], capture_output=True, text=True)
    if result.returncode or result.stdout.split()[:2] != ["uv", UV_VERSION]:
        raise InstallError("El uv privado no es compatible con esta máquina; no se activó otro entorno.")
    return uv


def python_for(state):
    if not state or not state.get("active"):
        raise InstallError("No hay instalación completa. Ejecuta ./install.sh primero.")
    path = RUNTIME / state["active"] / "bin" / "python"
    if not path.is_file():
        raise InstallError("El entorno está incompleto. Ejecuta ./install.sh --reinstall.")
    return path


def probe(python, config=None):
    code = ("import sys; assert sys.version_info[:2] == (3,12); "
            "sys.path.insert(0,sys.argv[1]); import orchestrator.__main__; "
            "from pathlib import Path; "
            "assert (Path(sys.argv[1])/'orchestrator/templates/base.html').is_file(); "
            "assert (Path(sys.argv[1])/'orchestrator/static/app.css').is_file()")
    command([python, "-I", "-B", "-c", code, ROOT])
    if config:
        check_config(python, config)


def check_config(python, config):
    config = Path(config).expanduser().resolve()
    if not config.is_file():
        raise InstallError(f"Configuración no encontrada: {config}")
    code = ("import sys;sys.path.insert(0,sys.argv[1]);from orchestrator.config import load;"
            "print(load(sys.argv[2]).data_dir.resolve())")
    data = Path(command([python, "-I", "-B", "-c", code, ROOT, config], capture=True).strip())
    if data == RUNTIME or RUNTIME in data.parents or config == RUNTIME or RUNTIME in config.parents:
        raise InstallError("Configuración y datos deben estar fuera de .aio-runtime (sólo dependencias desechables).")
    return str(config)


def install(args):
    with held_lock():
        state = read_state()
        if state is None:
            state = {"schema": SCHEMA, "root": str(ROOT), "owned": [], "active": None,
                     "fingerprint": None, "config": None}
            save_state(state)
        RUNTIME.mkdir(mode=0o700, exist_ok=True)
        before = fingerprint()
        config = str(Path(args.config).expanduser().resolve()) if args.config else state.get("config")
        if state["active"] and state.get("fingerprint") == before and not args.reinstall:
            probe(python_for(state), config)
            if config != state.get("config"):
                state["config"] = config
                save_state(state)
            print("Instalación ya verificada; no se reinstaló ni se arrancó ningún servicio.")
            return
        for name in ("cache", "python"):
            own(state, name).mkdir(exist_ok=True)
        uv = uv_tool(state, args.offline)
        target = own(state, "env-" + uuid.uuid4().hex)
        env = clean_env()
        env["UV_PROJECT_ENVIRONMENT"] = str(target)
        cmd = [uv, "--no-config", "sync", "--frozen", "--no-dev", "--python", "3.12"]
        if args.offline:
            cmd.append("--offline")
        command(cmd, env)
        python = target / "bin" / "python"
        probe(python, config)
        command([uv, "--no-config", "pip", "check", "--python", python], env)
        if fingerprint() != before:
            raise InstallError("El lock/manifiesto cambió durante la instalación; el entorno nuevo no se activó.")
        state.update(active=target.name, fingerprint=before, config=config)
        save_state(state)
        print("AIOrchestrator instalado y verificado. No se ha iniciado ni cambiado ningún servicio.")
        if config:
            print("Arranque: ./run.sh  |  comprobar configuración: ./run.sh --check-config")
        else:
            print("Configura config/local.toml siguiendo docs/INSTALLATION.md y ejecuta ./run.sh --config config/local.toml")


def uninstall(args):
    with held_lock():
        state = read_state()
        if state is None:
            print("Ya desinstalado. Configuración, datos y código conservados.")
            return
        if not shutil.rmtree.avoids_symlink_attacks:
            raise InstallError("Este Python no ofrece borrado seguro de directorios; no se retiró nada.")
        # Strict allowlist from our ownership journal, never config/, var/, .venv or source.
        # State remains until all owned directories are gone, so interruption is retryable.
        for name in state["owned"]:
            path = RUNTIME / name
            if path.exists():
                plain(path, True)
                shutil.rmtree(path)
        if RUNTIME.exists():
            RUNTIME.rmdir()
        MARKER.unlink()
        print("Desinstalado. Se conservan código, configuración, datos, respaldos y .venv previo; no se modificaron servicios.")


def run(argv, raw_python=False):
    with held_lock(shared=True) as fd:
        state = read_state()
        python = python_for(state)
        if state.get("fingerprint") != fingerprint():
            raise InstallError("Las dependencias del código cambiaron. Ejecuta ./install.sh antes de arrancar.")
        if raw_python:
            os.set_inheritable(fd, True)
            os.chdir(ROOT)
            os.execve(python, [str(python), "-B", *argv], clean_env())
        # Resolve explicit config relative to the caller, before changing cwd.
        config = None
        for i, value in enumerate(argv):
            if value == "--config" and i + 1 < len(argv):
                config = check_config(python, argv[i + 1])
                argv[i + 1] = config
            elif value.startswith("--config="):
                config = check_config(python, value.partition("=")[2])
                argv[i] = "--config=" + config
        if config is None and state.get("config") and not any(x in argv for x in ("-h", "--help")):
            argv = ["--config", check_config(python, state["config"])] + argv
        # exec retains lock for the entire server lifetime, including failures/signals.
        os.set_inheritable(fd, True)
        os.chdir(ROOT)
        code = "import sys;sys.path.insert(0,sys.argv.pop(1));from orchestrator.__main__ import main;raise SystemExit(main())"
        os.execve(python, [str(python), "-I", "-B", "-c", code, str(ROOT), *argv], clean_env())


def main(argv=None):
    if sys.platform != "linux":
        raise InstallError("El servidor necesita Linux (fcntl/systemd). Windows se usa como cliente web; no se admite instalación nativa Windows.")
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ("run", "python"):
        run(argv[1:], raw_python=argv[0] == "python")
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    setup = sub.add_parser("install", help="Instala dependencias fijadas sin arrancar servicios")
    setup.add_argument("--config", help="Configuración existente; se valida y recuerda sin modificarla")
    setup.add_argument("--reinstall", action="store_true", help="Prepara un entorno nuevo; activa sólo tras verificarlo")
    setup.add_argument("--offline", action="store_true", help="Usa sólo uv/Python/paquetes ya disponibles")
    sub.add_parser("uninstall", help="Retira sólo dependencias propias; conserva código y datos")
    args = parser.parse_args(argv)
    (install if args.action == "install" else uninstall)(args)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (InstallError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
