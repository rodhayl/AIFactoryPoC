"""Pinned Git reads and an optional private, fast-forward-only integrator mailbox."""

import contextlib, json, os, re, subprocess, tempfile
from pathlib import Path
from .goals import GoalError, branch, digest, enc, need, path

OID = re.compile(r"[0-9a-f]{40}")


def git(repo, *args, data=None, env=None, ok=(0,), binary=False):
    base = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }
    p = subprocess.run(
        [
            "git",
            "--literal-pathspecs",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "http.followRedirects=false",
            "-C",
            str(repo),
            *args,
        ],
        input=data,
        capture_output=True,
        timeout=20,
        env={**base, **(env or {})},
    )
    if p.returncode not in ok:
        raise GoalError(
            "Git no pudo verificar o entregar la operación; se conserva el estado."
        )
    return p.stdout if binary else p.stdout.decode("utf-8", errors="strict").strip()


def identity(repo):
    r = Path(repo)
    need(
        r.is_absolute()
        and r == r.resolve()
        and Path(git(r, "rev-parse", "--show-toplevel")) == r,
        "Checkout no verificable.",
    )
    common = Path(
        git(r, "rev-parse", "--path-format=absolute", "--git-common-dir")
    ).resolve()
    b = git(r, "symbolic-ref", "--short", "HEAD")
    return str(common), b


def sha(repo, ref):
    s = git(repo, "rev-parse", "--verify", ref + "^{commit}")
    need(OID.fullmatch(s), "Commit no verificable.")
    return s


def ancestor(repo, one, two):
    if not (OID.fullmatch(one or "") and OID.fullmatch(two or "")):
        return False
    return git(repo, "merge-base", one, two, ok=(0, 1)) == one


def scoped_head(repo, base, receipt):
    refs = set(re.findall(r"(?<![0-9a-fA-F])[0-9a-f]{40}(?![0-9a-fA-F])", enc(receipt)))
    tip = sha(repo, "HEAD")
    good = []
    for s in refs:
        if s == base:
            continue
        try:
            if ancestor(repo, base, s) and ancestor(repo, s, tip):
                good.append(s)
        except GoalError:
            continue
    maximal = [
        s for s in good if not any(s != t and ancestor(repo, s, t) for t in good)
    ]
    return maximal[0] if len(maximal) == 1 else ""


def file_bytes(repo, head, rel, *, max_bytes=2 * 1024 * 1024):
    if not OID.fullmatch(head or ""):
        return None
    p = path(rel)
    row = git(repo, "ls-tree", head, "--", p)
    columns = row.partition("\t")
    if columns[2] != p or not re.fullmatch(
        "100(644|755) blob [0-9a-f]{40}", columns[0]
    ):
        return None
    blob = columns[0].split()[-1]
    size = int(git(repo, "cat-file", "-s", blob))
    if size > max_bytes:
        return None
    return git(repo, "cat-file", "blob", blob, binary=True)


def git_proof(repo, base, head, c):
    if not head:
        return None
    f = file_bytes(repo, head, c["path"])
    if f is None:
        return None
    if c["kind"] == "git_changed" and file_bytes(repo, base, c["path"]) != f:
        return {"kind": "git_changed", "base": base, "head": head, "path": c["path"]}
    if c["kind"] == "git_text" and c["text"].encode() in f:
        return {"kind": "git_text", "head": head, "path": c["path"], "text": c["text"]}
    return None


def channels(raw):
    out = {}
    for v in raw:
        need(
            isinstance(v, dict)
            and {"project", "checkout", "branch", "origin", "recipient"} <= v.keys()
            and v.keys() <= {"project", "checkout", "branch", "origin", "recipient", "signer"},
            "Canal de integración inválido.",
        )
        p = Path(v["checkout"])
        need(
            p.is_absolute() and p == p.resolve() and p.is_dir(),
            "Ruta del canal no válida.",
        )
        need(
            re.fullmatch(
                r"(https://github\.com/|git@github\.com:)[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}",
                v["origin"],
            )
            and v["origin"] == git(p, "remote", "get-url", "origin")
            and git(p, "remote", "get-url", "--push", "origin") == v["origin"],
            "El origen del canal no coincide con el autorizado.",
        )
        need(
            v["project"] not in out
            and branch(v["branch"]).startswith("coordination/")
            and re.fullmatch(r"[A-Za-z0-9_.@-]{1,100}", v["recipient"])
            and (not v.get("signer") or re.fullmatch(r"[0-9A-F]{40}|[0-9A-F]{64}", v["signer"])),
            "Destino del canal no válido.",
        )
        out[v["project"]] = dict(v)
    return out


class Mailbox:
    def __init__(self, settings):
        self.v = settings
        self.p = Path(settings["checkout"])
        self.ref = "refs/heads/" + branch(settings["branch"])

    def refresh(self):
        need(
            git(self.p, "remote", "get-url", "origin") == self.v["origin"]
            and git(self.p, "remote", "get-url", "--push", "origin")
            == self.v["origin"],
            "Origen del canal modificado.",
        )
        private = "refs/aio-goal-mail/" + digest([self.v["project"], self.ref])[:32]
        git(
            self.p,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "origin",
            self.ref + ":" + private,
        )
        return sha(self.p, private)

    def read(self, at, rel):
        data = file_bytes(self.p, at, rel)
        return None if data is None else json.loads(data)

    def read_receipt(self, at, rel):
        value = self.read(at, rel)
        if value is None:
            return None
        signer = self.v.get("signer")
        need(signer, "El acuse Git carece de firmante de dot verificado en la configuración.")
        commit = git(self.p, "log", "-1", "--full-history", "--format=%H", at, "--", rel)
        need(
            OID.fullmatch(commit)
            and file_bytes(self.p, commit, rel) == file_bytes(self.p, at, rel),
            "No se pudo vincular el acuse a su commit firmado.",
        )
        signature = git(self.p, "show", "-s", "--format=%G? %GF %GP", commit).split()
        need(signature and signature[0] in ("G", "U") and signer in signature[1:],
             "La firma del acuse no coincide con el destinatario configurado.")
        return value

    def publish(self, eid, entry):
        need(
            re.fullmatch("[0-9a-f]{64}", eid) and digest(entry) == eid,
            "Evento de entrega inválido.",
        )
        at = self.refresh()
        out = "goal-events/out/" + eid + ".json"
        existing = self.read(at, out)
        if existing is not None:
            need(existing == entry, "Identidad de evento en conflicto.")
            return
        idx = self.read(at, "goal-events/index.json") or {
            "schema": "aio-goal-events/1",
            "events": [],
        }
        need(
            idx.get("schema") == "aio-goal-events/1"
            and isinstance(idx.get("events"), list),
            "Índice no verificable.",
        )
        idx["events"] = list(dict.fromkeys([*idx["events"], eid]))
        with tempfile.TemporaryDirectory() as d:
            env = {"GIT_INDEX_FILE": str(Path(d) / "index")}
            git(self.p, "read-tree", at, env=env)
            for name, obj in [(out, entry), ("goal-events/index.json", idx)]:
                blob = git(
                    self.p,
                    "hash-object",
                    "-w",
                    "--stdin",
                    data=(enc(obj) + "\n").encode(),
                )
                git(
                    self.p,
                    "update-index",
                    "--add",
                    "--cacheinfo",
                    "100644," + blob + "," + name,
                    env=env,
                )
            tree = git(self.p, "write-tree", env=env)
            commit = git(
                self.p,
                "-c",
                "user.name=AIO integraciones",
                "-c",
                "user.email=aio@localhost",
                "commit-tree",
                tree,
                "-p",
                at,
                "-m",
                "Publicar entrega " + eid[:12] + " [skip ci] [skip actions]",
            )
            git(self.p, "push", "--porcelain", "origin", commit + ":" + self.ref)
