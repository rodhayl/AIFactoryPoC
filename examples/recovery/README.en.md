# AIFactoryPoC

[Leer en español](README.md) · [Run the demo](#run-the-demo) · [Project case on Movibe Coding](https://movibecoding.com/projects/aifactory-poc?lang=en)

**From an idea to code changes you can review.** I designed an AI factory to break a software objective into dependent tasks, prepare changes in an authorised repository and show what was done before anyone integrates it.

This repository tests one critical part: **if a process stops after saving a result, a new process recovers the receipt without dispatching the task again. The next task waits for the operator to accept the result.** The demo is deterministic: it does not edit project code, call a model or use Tailscale.

![From an objective to reviewable changes: approved scope, a plan and dependent tasks, an authorised executor, and changes with receipts for review. A separate band shows the tested local PoC workflow.](docs/media/idea-a-revision.en.svg)

## How an idea reaches the code

Imagine adding a CSV export option to an application. Before starting, I would specify which files may change, which columns the export needs and how to check that existing behaviour still works. Within those limits, a coordinator can propose a plan, sequence implementation and checking, and present the executor's delivery alongside the change and its evidence.

| Level | What it covers |
|---|---|
| **Source coordinator** | The implementation behind the PoC prepares plans. In the supervised workflow, approving a revision enables cards and they are dispatched only when their dependencies are verified. A configured executor can work in the authorised checkout, branch and paths. The coordinator checks the receipt against the Git reference and criteria. A separate reviewer can integrate it if appropriate. |
| **AIFactoryPoC** | Two fixed tasks, synthetic data, SQLite state, simulated transport and acceptance through the CLI. This shows control and recovery, not code generation or a full run with a real provider. |
| **Your own installation** | You can design a version that uses a local model for plans or changes and a review panel reachable from another authorised device. These are architecture options; this repository does not install or validate them. |

Approving a plan sets the scope; it does not grant tool permissions on its own. A receipt records what an executor reports. A Git reference lets you examine the actual bytes delivered; neither a receipt nor a commit proves that tests passed or that someone accepted the result.

## Run the demo

From the repository root on **Linux with Python 3.12, venv and SQLite**. Use the same terminal. This does not require a GPU, API keys or pip packages.

```sh
lab=$(mktemp -d)
python3.12 -m venv --without-pip "$lab/env"
"$lab/env/bin/python" -m zipapp src -o "$lab/factory.pyz"
demo() { "$lab/env/bin/python" -I "$lab/factory.pyz" --state "$lab/run" "$@"; }
demo init
```

The first card, `draft`, counts three samples. The second, `decision`, compares the count with a threshold of three. Each command starts a new process using the same database.

```sh
demo run draft || printf 'Exit: %s\n' "$?"  # Expected: 1. The plan is not approved.
demo approve
demo run draft --interrupt-after-receipt || printf 'Exit: %s\n' "$?"  # Expected: 75.
demo status
demo run draft
```

At exit **75**, the receipt is stored but has not been reconciled: `status` shows `intent` and one dispatch. The final command recovers **the count of 3**, reaches `received` and leaves **one dispatch**. The result is not yet accepted.

```sh
demo run decision || printf 'Exit: %s\n' "$?"  # Expected: 1. Accept draft first.
demo accept draft
demo run decision
demo accept decision
```

The second card starts only after acceptance. Expect **“Umbral alcanzado” (“Threshold reached”)**, with **two dispatches total**. To inspect the state, run `demo serve`, open the printed local address and stop the viewer with **Ctrl+C**. It is an unauthenticated, read-only JSON view on loopback. **Do not expose it to the network.**

![Reproduced local run: exit 75, count 3 recovered with one dispatch, explicit acceptance and threshold reached with two total dispatches.](docs/media/evidencia.en.svg)

**What was verified:** an isolated Linux run reproduced those steps and returned the same final state through local HTTP and the CLI. The original report records eight passing tests; the suite was not rerun for the editorial review. The counter records dispatches in the demo, not effects on external services. If the intent exists without a receipt, the demo stops rather than retrying. It does not show recovery after disk loss, tolerance to arbitrary failures or exactly-once external writes.

```sh
"$lab/env/bin/python" -B -m unittest discover -s tests -v
```

The viewer test needs permission to open a local socket. Remove the temporary directory you created when you are finished.

## How I would adopt it in a team

1. **Start with a small, reversible change.** Use an authorised repository, an isolated work copy and criteria someone else can check. Request the change and its evidence before integrating it.
2. **Add a local model where it earns its place.** It may help propose a plan or draft code. Keep the model API on the machine, limit what files it receives and preserve independent review of its result. This demo runs no AI model.
3. **For remote access, share the review interface only.** In your own installation, [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) can make a panel designed for this purpose reachable inside your private network. Restrict devices or users and protect records at the application layer. Do not expose the demo viewer, source files, model API or execution channel.

The demo incurs no API fees because it makes no provider calls. A local model still uses hardware, power and maintenance. Before expanding, compare time to an accepted change, rework and human review time; the [GovernanceAIAdvisor guide](https://movibecoding.com/blog/ai-cost-per-ticket) explains how to evaluate cost alongside delivery.

[Technical article](https://movibecoding.com/blog/aifactory-receipt-recovery) · [Demo code](src/demo.py) · [Workflow tests](tests/test_demo.py) · [Contract tests](tests/test_contract.py) · [Demo architecture](docs/arquitectura.svg) · [Technical sequence](docs/secuencia.svg) · [Provenance](docs/material.md) · [MIT License](../../LICENSE)
