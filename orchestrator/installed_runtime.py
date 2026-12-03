"""Select a managed installation or the pre-existing legacy venv, without effects."""
from pathlib import Path


def interpreter(checkout):
    checkout = Path(checkout)
    # Never silently fall back from a declared managed installation to an old venv.
    # python.sh validates ownership, lock, dependency identity and active generation.
    if (checkout / ".aio-install.json").exists() or (checkout / ".aio-install.json").is_symlink():
        return checkout / "python.sh"
    return checkout / ".venv/bin/python"


def has_environment(checkout):
    checkout = Path(checkout)
    return ((checkout / ".aio-install.json").is_file()
            if interpreter(checkout) == checkout / "python.sh"
            else (checkout / ".venv/pyvenv.cfg").is_file())
