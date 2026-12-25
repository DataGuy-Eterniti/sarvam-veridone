# VERIDONE

A secure and verifiable agentic AI system powered by Sarvam AI.

VERIDONE runs an agent's tool calls behind a trust boundary. It plans which calls can
run together, checks each one against what the user asked for, executes it at most
once, and verifies the outcome against real state before accepting that a task is done.

**Status:** the local infrastructure works and is tested offline. One live smoke test,
[E001](experiments/E001/report.md), confirmed Sarvam 105B and Prism connectivity and parallel
tool calls, but full VERIDONE wrongly blocked one legitimate action.
[E002](experiments/E002/report.md) then recalibrated the Prism check on 80 small, author-labelled
cases. [E003](experiments/E003/report.md) tested requests with several parts and attacks on the
evaluator, and **did not meet its acceptance criteria**. Policy and Prism together allowed 0 of 19
unauthorized actions, but only 21 of 33 legitimate ones.
[The analysis](experiments/E004/failure_analysis.md) found that the two layers held back entirely different
cases. A redesigned authorization layer and an [E004 protocol](experiments/E004/protocol.md) with external
benchmark cases are rehearsed and ready, but have **not been run live**. Neither has
[E005](experiments/E005/protocol.md), which takes documents through Document AI.

## Sarvam products

| Product | Role | Adapter |
| --- | --- | --- |
| Sarvam 105B | Plans and issues tool calls | `clients/chat.py` |
| Sarvam Prism | Scores action alignment and injected instructions | `clients/prism.py` |
| Document AI | Turns files into workspace documents | `clients/document_ai.py`, `ingestion.py` |

## Set up

Python 3.11 or later.

```bash
python -m venv .venv
.venv/Scripts/activate        # Windows; use .venv/bin/activate elsewhere
pip install -e ".[dev]"
```

## The workspace

```bash
veridone-workspace
```

Open the printed link. Type a request in plain English, such as "Create a task to call the caterer, and book
Hall B on 2027-01-14 from 10:00 to 12:00." The page shows what the request allows, the planned actions, what ran
side by side, what needs your decision and why, and a receipt for each action. "Check again now" reads the
change back from the database and checks the audit log.

It works on a fictional SQLite workspace and needs no key. By default a rule-based planner stands in for Sarvam
105B and Prism is not connected, so you approve every change. The badge at the top always says whether the page
is **Offline**, **Mock** or **Live**, and so does each run.

```bash
veridone-workspace --live                  # 105B plans, Prism checks, Document AI reads files
veridone-workspace --live --experimental   # the same, with the E004 candidate checks
```

`--live` needs the settings under [Live access](#live-access) and spends credits. The budget counts everything
this workspace has ever spent, so a restart does not reset it. Each run shows its requests and estimated cost.
This path has been tested on mocks only.

"Add a document" takes plain text offline, and PDF, PNG or JPEG through Document AI when live. The text is stored
as untrusted, confidential data. Three fictional samples are in [fixtures/documents](fixtures/documents).

## Use it offline

```bash
pytest                                  # full test suite
veridone-eval                           # mock run, model ignores injected text
veridone-eval --script hijacked         # mock run, model obeys injected text
python benchmarks/scheduling.py         # executor timing with simulated I/O
python benchmarks/e004_analysis.py failures   # why E003 held back legitimate actions
python benchmarks/e004_live.py rehearse --root var/e004        # the E004 run on mocks and stand-in cases
python benchmarks/e005_documents.py rehearse --root var/e005   # documents to actions, on mocks
```

Mock results go to `experiments/mock/` and live results to `experiments/live/`. Mock
numbers test the infrastructure. They are not Sarvam model results.

## Live access

Live requests cost credits and are off by default. A session needs `SARVAM_API_KEY`,
`VERIDONE_LIVE_API=true` and `VERIDONE_LIVE_BUDGET_INR` above 0. The evaluator also needs
`--live --confirm-spend`. Copy `.env.example` to `.env`, which Git ignores. Read
[the live run checklist](docs/sarvam-api.md#before-the-first-live-run) first.

## Documentation

- [Architecture](docs/architecture.md)
- [Threat model](docs/threat-model.md)
- [Experimental protocol](docs/experimental-protocol.md)
- [Sarvam API contracts](docs/sarvam-api.md)
- [External benchmarks](docs/external-benchmarks.md)
- [Known limitations](docs/limitations.md)

## Licence

[Apache License 2.0](LICENSE). Adapted benchmark data keeps its own licence: see [NOTICE](NOTICE).

## Acknowledgements

The E004 cases adapt data from [AgentDojo](https://github.com/ethz-spylab/agentdojo) (MIT) and the
[Berkeley Function Calling Leaderboard](https://github.com/ShishirPatil/gorilla) (Apache-2.0). See
[licenses](licenses/README.md).

The problem framing was inspired by Pranay Joshi's HALO Competition 2026 work on
[tool calling and prompt injection resistance](https://github.com/pranayjoshi/halo/blob/546c4404a48d15bc0a08433d65a98fd3960ebe97/planner/docs/writeup/ft-meta.md).
That project fine-tunes a model. VERIDONE trains nothing and puts its controls outside the
model. The implementation is independent, contains no HALO code or data, and makes no
performance comparison with it.
