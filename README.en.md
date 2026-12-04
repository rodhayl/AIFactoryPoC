# AIFactoryPoC

[Español](README.md) · [Visual case study](https://movibecoding.com/projects/aifactory-poc/?lang=en) · [Implementation guide](https://movibecoding.com/blog/aifactory-receipt-recovery/?lang=en)

## From an idea to an implementation you can review

**A local AI Factory for planning work, assigning code changes to agents and deciding what to integrate with the code and tests in front of you.** Instead of losing decisions across conversations, the coordinator preserves the goal, tasks, dependencies and the results of each attempt.

This repository includes the Python server, web interface, SQLite store, execution graph, scheduler and adapters. You can configure a local model, connect authorized executors and reach your own dashboard through Tailscale Serve configured in your private network. Scope and acceptance remain under the operator's control.

## An example that needs more than a generated screen

A team needs to book shared equipment. **If two people select the same slot at the same time, only one may get the booking.** Cancelling must release the slot without erasing its history.

![From a booking goal to shared rules, API, calendar and test work, integration and a human decision.](docs/media/aifactory-poc-booking-story.en.svg)

The implementation plan separates decisions needed first from work that can proceed in parallel:

| Step | Work and expected result |
|---|---|
| **Agree the rules** | One resource, fixed one-hour slots from 09:00 to 17:00 and one active booking per resource, date and hour. Define booking, conflict and cancellation before coding. |
| **Divide the implementation** | One agent builds the API and persistence; another, the calendar and its states; another, the tests. All three share the same contract. |
| **Integrate** | The API decides which booking is accepted. The calendar displays the real response rather than an optimistic confirmation that may be wrong. |
| **Test contention** | Two concurrent HTTP requests: one returns 201, the other 409, leaving one active booking. Cancelling allows the slot to be booked again. |
| **Review and accept** | A person reviews the change, results and limits before integration. Finishing a task is not the same as approving it. |

**The booking demo is a standalone reference implementation, not evidence that AIFactoryPoC executed those three agents.** It makes the expected result and the factory's acceptance criteria tangible.

![Two requests compete for 10:00–11:00: one confirmation, one conflict; cancellation releases the slot.](docs/media/aifactory-poc-booking-race.en.svg)

### Try the booking implementation

Python 3.10 or later; no additional dependencies:

```sh
cd examples/equipment-booking
python3 app.py
```

Open `http://127.0.0.1:8765/`, choose a day and an available slot, then click **Send two concurrent requests**. Cancel the booking and repeat the flow. The interface supports English and Spanish.

```sh
python3 -m unittest -v test_app.py
```

The 3 December 2026 review passed six HTTP tests: a real race, cancellation and rebooking, independent slots, invalid input, restart persistence and calendar delivery. The demo uses synthetic data, listens only on loopback and has no authentication: do not expose it to the Internet. [Source and scope](examples/equipment-booking/README.md).

## What the coordinator adds

![Local architecture: private Tailscale access, dashboard and state, configured model, authorized executors and code review.](docs/media/aifactory-poc-local-architecture.en.svg)

- **Supervised planning:** an objective, scope, criteria and explicit dependencies for each task.
- **Authorized execution:** your own destinations and profiles, with a queue, reservation and intent persisted before dispatch.
- **Recoverable state:** SQLite, checkpoints and journals retain the original attempt; a missing response does not automatically authorize another dispatch.
- **Separate review:** technical receipts, checks and an optional model opinion do not replace operator acceptance.
- **Models and access under your control:** a local planner using its configured compatible profile; adapters for Codex, ACP, Herdr and Git channels as configured. Tailscale provides access to the dashboard without turning it into a public website.

Persisted tasks and results are execution memory; they are not presented as document RAG on their own. Installing the coordinator does not create accounts, agent sessions or provider permissions. [Channels and destinations](docs/CANALES.md).

## Install the factory, not only the demo

The coordinator requires Python 3.12 and the dependencies pinned in `uv.lock`. Its example configuration starts with no projects, agents or model calls enabled.

```sh
cp config/local.example.toml config/local.toml
# Configure your origin, allowed hosts and authorized identities.
./install.sh --config config/local.toml
./python.sh -m orchestrator --config config/local.toml --check-config
./run.sh --config config/local.toml
```

[Installation and Tailscale access](docs/INSTALLATION.md) · [Review the minutes change and its evidence](docs/MINUTES.en.md) · [Full local-model walkthrough in Spanish](docs/RECORRIDO.md) · [Separate recovery example](examples/recovery/README.en.md). The installation guide is in Spanish.

[Local review cycles](docs/LOCAL_REVIEW_CYCLES.md#english) are off by default and enabled per project. This mode does not support remote execution. In an authorized local session, Codex edits the permitted files with `.git` in read-only mode. AIO checks the paths, creates the attempt-linked commit and runs the approved test against that SHA. If a criterion fails, the cycle can request a correction within the approved limit. The [documented native trial](docs/evidence/local-cycle-owner-20261204.md) finished ready for human review, without automatic acceptance or integration.

## Evidence and limits: keep the runs separate

The coordinator walkthrough documents a local model proposing two tasks and a Pi agent making a real code edit; all five test values passed. The draft needed a human correction and tasks were transferred manually. The operator reviewed and approved the sample code change. The first task remained pending a decision because a linked receipt was missing; the second did not run. This does not claim a complete autonomous cycle or a production deployment.

The recovery example uses a simulated executor to check receipt recovery without duplicate dispatch and explicit acceptance before continuation. Separately, the booking demo tests the functionality described above.

## Distribution and license

Operational state and configuration, credentials, private histories, installation-specific deployment recipes and an external Trading renderer without verified redistribution authorization are excluded. The example configuration contains no operational destinations. Agent executables, model weights and third-party dependencies are obtained separately under their own licenses.

Original code under [MIT](LICENSE). Created by David Muñoz.
