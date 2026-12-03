#!/usr/bin/env python3
"""Prepare a candidate from a current destination and immutable delivered commits.
Local-only: deliberately never pushes, switches anyone's checkout, or runs a
command from an event. The assigned integrator resolves conflicts and tests the
result before publication and receipt. All targets come from the approved goal.
"""

import argparse, json, os, re, subprocess
from pathlib import Path

OID = re.compile("[0-9a-f]{40}")


def run(p, *args, check=True):
    r = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(p), *args],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
        },
    )
    if check and r.returncode:
        raise ValueError(
            "Git no pudo preparar la integración. Concilia el destino sin forzar una actualización."
        )
    return r


def prepare(repo, workspace, destination, base, heads):
    repo = Path(repo).resolve()
    workspace = Path(workspace).absolute()
    if not (
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]+", destination)
        and destination not in ("main", "master", "HEAD")
        and run(
            repo, "check-ref-format", "refs/heads/" + destination, check=False
        ).returncode
        == 0
    ):
        raise ValueError("Rama de integración no válida.")
    if not heads or not all(OID.fullmatch(v or "") for v in [base, *heads]):
        raise ValueError("Usa SHA de commit completos.")
    actual = run(
        repo, "rev-parse", "--verify", "refs/heads/" + destination + "^{commit}"
    ).stdout.strip()
    if actual != base:
        raise ValueError(
            "La base cambió. Usa la cabeza vigente y vuelve a comprobar la combinación."
        )
    if (
        workspace.exists()
        or workspace.resolve() != workspace
        or repo in workspace.parents
        or workspace in repo.parents
    ):
        raise ValueError("La integración requiere un directorio nuevo separado.")
    # Check all inputs before creating a worktree. A reported SHA is not authority to fetch a foreign repo.
    for h in heads:
        run(repo, "cat-file", "-e", h + "^{commit}")
    run(repo, "worktree", "add", "--detach", str(workspace), base)
    for head in dict.fromkeys(heads):
        if (
            run(
                workspace, "merge-base", "--is-ancestor", head, "HEAD", check=False
            ).returncode
            == 0
        ):
            continue
        r = run(workspace, "merge", "--no-edit", "--no-gpg-sign", head, check=False)
        if r.returncode:
            conflicts = run(
                workspace, "diff", "--name-only", "--diff-filter=U"
            ).stdout.splitlines()
            return dict(
                state="resolve_in_integrator_workspace" if conflicts else "merge_error",
                remaining=head,
                workspace=str(workspace),
                conflicts=conflicts,
                base=base,
                destination=destination,
            )
    return dict(
        state="ready_for_combined_check",
        workspace=str(workspace),
        candidate=run(workspace, "rev-parse", "HEAD").stdout.strip(),
        base=base,
        destination=destination,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("repo", "workspace", "destination", "base"):
        p.add_argument("--" + k, required=True)
    p.add_argument("--head", action="append", required=True)
    a = p.parse_args()
    try:
        result = prepare(a.repo, a.workspace, a.destination, a.base, a.head)
        print(json.dumps(result, ensure_ascii=False))
        raise SystemExit(0 if result["state"] == "ready_for_combined_check" else 2)
    except ValueError as e:
        p.exit(2, str(e) + "\n")
