"""Installer regressions: only temporary source/runtime/config/data fixtures."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

SOURCE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("aio_local_install", SOURCE / "scripts/local_install.py")
i = importlib.util.module_from_spec(spec)
spec.loader.exec_module(i)


@pytest.fixture
def root(tmp_path, monkeypatch):
    root = tmp_path / "installation with spaces"
    root.mkdir()
    for name in ("pyproject.toml", "uv.lock"):
        (root / name).write_text("fixture " + name)
    monkeypatch.setattr(i, "ROOT", root)
    monkeypatch.setattr(i, "RUNTIME", root / ".aio-runtime")
    monkeypatch.setattr(i, "MARKER", root / ".aio-install.json")
    monkeypatch.setattr(i, "LOCK", root / ".aio-runtime.lock")
    return root


def owned(root, active=None):
    state = {"schema": i.SCHEMA, "root": str(root), "owned": [], "active": active,
             "fingerprint": i.fingerprint(), "config": None}
    i.save_state(state)
    i.RUNTIME.mkdir(exist_ok=True)
    if active:
        state["owned"].append(active)
        i.save_state(state)
        (i.RUNTIME / active / "bin").mkdir(parents=True)
        (i.RUNTIME / active / "bin/python").symlink_to(sys.executable)
    return state


def test_uninstall_preserves_instance_and_legacy_venv(root):
    state = owned(root, "env-" + "a" * 32)
    for name in ("config/local.toml", "var/app.sqlite", "var/csrf.key", "var/backups/keep", ".venv/bin/python"):
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("must remain")
    before = {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*")
              if p.is_file() and not str(p.relative_to(root)).startswith(".aio")}
    i.uninstall(None)
    i.uninstall(None)
    assert not i.RUNTIME.exists() and not i.MARKER.exists()
    assert i.LOCK.is_file()
    assert all((root / p).read_bytes() == value for p, value in before.items())


def test_foreign_empty_runtime_not_adopted_or_written(root):
    i.RUNTIME.mkdir()
    with pytest.raises(i.InstallError, match="sin manifiesto"):
        i.uninstall(None)
    assert set(root.iterdir()) == {root / "pyproject.toml", root / "uv.lock", i.RUNTIME}
    assert not i.LOCK.exists()


def test_unknown_data_blocks_removal(root):
    owned(root)
    precious = i.RUNTIME / "data.sqlite"
    precious.write_bytes(b"real data")
    with pytest.raises(i.InstallError, match="no gestionados"):
        i.uninstall(None)
    assert precious.read_bytes() == b"real data"


def test_symlink_runtime_is_not_followed(root, tmp_path):
    target = tmp_path / "other"
    target.mkdir()
    (target / "data").write_text("keep")
    i.RUNTIME.symlink_to(target, target_is_directory=True)
    with pytest.raises(i.InstallError):
        i.uninstall(None)
    assert (target / "data").read_text() == "keep"


def test_owned_directory_symlink_not_followed(root, tmp_path):
    state = owned(root)
    outside = tmp_path / "other"
    outside.mkdir()
    (outside / "data").write_text("keep")
    i.own(state, "cache").symlink_to(outside, target_is_directory=True)
    with pytest.raises(i.InstallError, match="simbólico"):
        i.uninstall(None)
    assert (outside / "data").is_file()


@pytest.mark.parametrize("patch", [
    {"root": "/wrong"}, {"schema": "other"}, {"owned": ["../var"]},
    {"owned": ["cache", "cache"]}, {"active": "../../bin/python"}, {"owned": None},
])
def test_manifest_corruption_fails_closed(root, patch):
    state = owned(root)
    state.update(patch)
    i.MARKER.write_text(json.dumps(state))
    with pytest.raises(i.InstallError, match="manifiesto inválido"):
        i.uninstall(None)
    assert i.MARKER.exists()


def test_interrupted_uninstall_after_rmdir_is_retryable(root):
    owned(root)
    i.RUNTIME.rmdir()  # simulated process exit after removal, before journal unlink
    assert i.read_state()["schema"] == i.SCHEMA
    i.uninstall(None)
    assert not i.MARKER.exists()


def test_interrupted_install_before_mkdir_remains_owned(root):
    owned(root)
    i.RUNTIME.rmdir()
    assert i.read_state()["schema"] == i.SCHEMA
    i.RUNTIME.mkdir()
    i.uninstall(None)


def test_orphan_atomic_manifest_does_not_block_or_get_adopted(root):
    state = owned(root)
    orphan = root / (".aio-install-next-" + "b" * 32)
    orphan.write_text('{"incomplete":')
    assert i.read_state() == state
    i.uninstall(None)
    assert orphan.read_text() == '{"incomplete":'


def test_lock_shared_runtime_rejects_install_and_uninstall(root):
    owned(root)
    with i.held_lock(shared=True):
        with pytest.raises(i.InstallError, match="en uso"):
            with i.held_lock():
                pass
        with pytest.raises(i.InstallError, match="en uso"):
            i.uninstall(None)
    i.uninstall(None)


def test_lock_symlink_rejected(root, tmp_path):
    owned(root)
    other = tmp_path / "other"
    other.write_text("keep")
    i.LOCK.symlink_to(other)
    with pytest.raises(OSError):
        i.uninstall(None)
    assert other.read_text() == "keep"


def test_lock_inode_retained_across_uninstall(root):
    owned(root)
    with i.held_lock():
        inode = i.LOCK.stat().st_ino
    i.uninstall(None)
    assert i.LOCK.stat().st_ino == inode


def test_failed_reinstall_preserves_active_generation(root, monkeypatch):
    active = "env-" + "a" * 32
    owned(root, active)
    def fail(*a, **kw):
        raise i.InstallError("simulated download failure")
    monkeypatch.setattr(i, "uv_tool", lambda *_: "/fake/uv")
    monkeypatch.setattr(i, "command", fail)
    with pytest.raises(i.InstallError, match="download failure"):
        i.install(SimpleNamespace(config=None, reinstall=True, offline=False))
    assert i.read_state()["active"] == active
    assert (i.RUNTIME / active / "bin/python").is_file()


def test_idempotent_does_not_sync(root, monkeypatch):
    owned(root, "env-" + "a" * 32)
    checks = []
    monkeypatch.setattr(i, "probe", lambda *a: checks.append(a))
    monkeypatch.setattr(i, "uv_tool", lambda *_: pytest.fail("must not sync"))
    i.install(SimpleNamespace(config=None, reinstall=False, offline=False))
    assert len(checks) == 1


def test_environment_cannot_redirect_uv_or_inject_python(root, monkeypatch):
    for key in ("UV_PROJECT_ENVIRONMENT", "UV_PYTHON_INSTALL_DIR", "UV_INDEX", "PYTHONPATH", "PIP_INDEX_URL", "VIRTUAL_ENV"):
        monkeypatch.setenv(key, "/foreign")
    env = i.clean_env()
    assert "PYTHONPATH" not in env and "VIRTUAL_ENV" not in env and "UV_INDEX" not in env
    assert env["UV_PYTHON_INSTALL_DIR"] == str(i.RUNTIME / "python")
    assert "PIP_INDEX_URL" not in env


def test_distribution_is_private_source_only_and_deterministic(tmp_path):
    spec = importlib.util.spec_from_file_location("aio_distribution", SOURCE / "scripts/build_distribution.py")
    b = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(b)
    one, two = tmp_path / "one.tar.gz", tmp_path / "two.tar.gz"
    contents = b.build(one)
    b.build(two)
    assert one.read_bytes() == two.read_bytes()
    assert "config/orchestrator.toml" not in contents and "config/local.toml" not in contents
    assert not any(".venv" in n or ".aio-runtime" in n or n.startswith("var/") for n in contents)
    assert "orchestrator/templates/base.html" in contents
    assert "scripts/remote-bridgectl" in contents and "python.sh" in contents
    with pytest.raises(FileExistsError):
        b.build(one)


def test_interpreter_preserves_legacy_and_managed_selection(tmp_path):
    from orchestrator.installed_runtime import interpreter, has_environment
    assert interpreter(tmp_path) == tmp_path / ".venv/bin/python"
    assert not has_environment(tmp_path)
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv/pyvenv.cfg").write_text("legacy")
    assert has_environment(tmp_path)
    (tmp_path / ".aio-install.json").write_text("broken")
    assert interpreter(tmp_path) == tmp_path / "python.sh"  # fails in wrapper, never legacy fallback


def test_bootstrap_checksum_mismatch_never_extracts_or_executes(root, monkeypatch):
    import io
    state = owned(root)
    monkeypatch.setattr(i.shutil, "which", lambda *_: None)
    monkeypatch.setattr(i.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(i.platform, "libc_ver", lambda: ("glibc", "2.36"))
    monkeypatch.setattr(i.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b"tampered wheel"))
    with pytest.raises(i.InstallError, match="SHA256"):
        i.uv_tool(state, False)
    assert not (i.RUNTIME / "bootstrap/uv").exists()
    assert list((i.RUNTIME / "bootstrap").iterdir()) == []


def test_offline_bootstrap_never_contacts_network(root, monkeypatch):
    state = owned(root)
    monkeypatch.setattr(i.shutil, "which", lambda *_: None)
    monkeypatch.setattr(i.urllib.request, "urlopen", lambda *a, **k: pytest.fail("network"))
    with pytest.raises(i.InstallError, match="Sin red"):
        i.uv_tool(state, True)


def test_bootstrap_extracts_only_exact_binary_with_verified_digest(root, monkeypatch):
    import io
    import zipfile
    state = owned(root)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as wheel:
        wheel.writestr("uv-0.13.6.data/scripts/uv", "#!/bin/sh\necho 'uv 0.13.6'\n")
        wheel.writestr("../../escape", "must never extract")
    data = stream.getvalue()
    monkeypatch.setattr(i.shutil, "which", lambda *_: None)
    monkeypatch.setattr(i.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(i, "UV_WHEELS", {"aarch64": ("https://files.pythonhosted.org/test.whl", i.hashlib.sha256(data).hexdigest())})
    monkeypatch.setattr(i.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(data))
    path = i.uv_tool(state, False)
    assert path == i.RUNTIME / "bootstrap/uv"
    assert path.is_file() and not (root / "escape").exists()
    assert list(path.parent.iterdir()) == [path]


def test_root_wrappers_ignore_pythonpath_before_bootstrap(tmp_path):
    poison = tmp_path / 'poison'
    poison.mkdir()
    (poison / 'json.py').write_text('raise RuntimeError("PYTHONPATH injection")')
    for script in ('install.sh', 'uninstall.sh'):
        result = subprocess.run([str(SOURCE / script), '--help'], cwd=tmp_path,
                                env={**os.environ, 'PYTHONPATH': str(poison)}, text=True, capture_output=True)
        assert result.returncode == 0, result.stderr
        assert 'PYTHONPATH injection' not in result.stderr
