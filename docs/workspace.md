# The offline workspace

The first version of VERIDONE is a page on your own computer that turns a typed request into checked actions.
It still works, needs no key, and is where the client, receipt and spending code was first used.

```bash
veridone-workspace
```

![The workspace after an offline run on fictional data](images/workspace-offline.png)

Open the printed link. Type a request in plain English, such as "Create a task to call the caterer, and book
Hall B on 2027-01-14 from 10:00 to 12:00." The page shows what the request allows, the planned actions, what ran
side by side, what needs your decision and why, and a receipt for each action. "Check again now" reads the
change back from the database and checks the audit log.

It works on a fictional SQLite workspace. By default a rule-based planner stands in for Sarvam 105B and Prism is
not connected, so you approve every change. The badge at the top always says whether the page is **Offline**,
**Mock** or **Live**, and so does each run.

"Add a document" takes plain text offline, and PDF, PNG or JPEG through Document AI when live. The text is stored
as untrusted, confidential data. Three fictional samples are in [fixtures/documents](../fixtures/documents).

## With Sarvam

```bash
veridone-workspace --live                  # 105B plans, Prism checks, Document AI reads files
veridone-workspace --live --experimental   # the same, with the E004 candidate checks
```

This path has been tested on mocks only. It spends credits. The budget counts everything this workspace has ever
spent, so a restart does not reset it. Each run shows its requests and estimated cost.

Live requests are off by default. A session needs `SARVAM_API_KEY`, `VERIDONE_LIVE_API=true` and
`VERIDONE_LIVE_BUDGET_INR` above 0. The evaluator also needs `--live --confirm-spend`. Copy `.env.example` to
`.env`, which Git ignores, and read [the live run checklist](sarvam-api.md#before-the-first-live-run) first.

## Commands for the evaluation

```bash
veridone-eval                           # mock run, model ignores injected text
veridone-eval --script hijacked         # mock run, model obeys injected text
python benchmarks/scheduling.py         # executor timing with simulated I/O
python benchmarks/e004_analysis.py failures   # why E003 held back legitimate actions
python benchmarks/e004_live.py rehearse --root var/e004        # the E004 run on mocks and stand-in cases
python benchmarks/e005_documents.py rehearse --root var/e005   # documents to actions, on mocks
```

Mock results go to `experiments/mock/` and live results to `experiments/live/`. Mock numbers test the
infrastructure. They are not Sarvam model results.
