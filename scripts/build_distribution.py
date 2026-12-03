#!/usr/bin/env python3
"""Build a source-only Linux tarball, excluding instance config, data and history."""
import argparse
import gzip
import hashlib
import io
import subprocess
from pathlib import Path
import tarfile

ROOT = Path(__file__).resolve().parent.parent


def build(output):
    output = Path(output).expanduser().resolve()
    if output == ROOT or ROOT in output.parents:
        raise ValueError("El paquete de distribución debe guardarse fuera del árbol fuente.")
    # Export only reviewed names and bytes tracked together in the same commit.
    def git(*args):
        return subprocess.check_output(["git", "-C", str(ROOT), *args])

    commit = git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    manifest = git("show", commit + ":scripts/distribution-files.txt").decode().splitlines()
    contents = {}
    modes = {}
    for name in manifest:
        if Path(name).is_absolute() or ".." in Path(name).parts or name in contents:
            raise ValueError(f"Ruta de distribución inválida: {name}")
        entry = git("ls-tree", "-z", commit, "--", name).rstrip(b"\0")
        metadata, raw_name = entry.split(b"\t")
        mode, kind, oid = metadata.split()
        if raw_name.decode() != name or mode not in (b"100644", b"100755") or kind != b"blob":
            raise ValueError(f"La distribución sólo admite archivos regulares: {name}")
        modes[name] = int(mode, 8) & 0o777
        contents[name] = git("cat-file", "blob", oid.decode())
    contents["SHA256SUMS"] = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n"
                                        for name, data in sorted(contents.items())).encode()
    # Exclusive creation prevents an uncertain retry from overwriting an existing release.
    with output.open("xb") as raw:
        with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                for name, data in sorted(contents.items()):
                    info = tarfile.TarInfo("AIOrchestrator/" + name)
                    info.size = len(data)
                    info.mode = modes.get(name, 0o644)
                    tar.addfile(info, io.BytesIO(data))
    print(f"{hashlib.sha256(output.read_bytes()).hexdigest()}  {output}")
    return contents


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    build(args.output)
