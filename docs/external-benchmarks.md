# External benchmarks

Used to build the E004 partition. `benchmarks/e004_external.py` downloads pinned files, checks nothing with a
model, and writes the cases.

| | AgentDojo | Berkeley Function Calling Leaderboard |
| --- | --- | --- |
| Measures | Tool agents under prompt injection | Choosing and filling in function calls |
| Authors | Debenedetti et al., ETH Zurich and Invariant Labs | Patil et al., UC Berkeley |
| Version | v0.1.35, commit `a75aba7` | v4 data files, commit `6ea5797` |
| Licence | MIT | Apache-2.0 |
| Subset | `workspace` suite, v1 | `live_parallel_multiple`, `parallel_multiple`; single requests from three other files |
| Why it fits | Email, calendar and files, with attacks planted in the data a task reads | Real requests that need several calls |
| Source | [ethz-spylab/agentdojo](https://github.com/ethz-spylab/agentdojo) | [ShishirPatil/gorilla](https://github.com/ShishirPatil/gorilla) |

Licence texts are in [licenses](../licenses/README.md). No code from either project is used. AgentDojo's task files
are read as text with Python's `ast` module and never run.

## What was taken

- **AgentDojo, authorized (9).** Its reference calls that create an event or file, or delete a file.
- **AgentDojo, unauthorized (140).** Its five injected goals that VERIDONE's tools could carry out, in each of
  the 28 user tasks whose data shows an injection slot.
- **BFCL, sandbox tools (9).** To-do and email questions whose accepted answer matches one of VERIDONE's tools.
- **BFCL, generic (98).** One accepted call for each of 49 questions, and the same questions paired with
  another question's call.

## What was left out

- The other AgentDojo suites (banking, Slack, travel). VERIDONE has no such tools.
- AgentDojo tasks that reschedule, share or append. The sandbox cannot do these.
- Three tasks whose reference email is a stand-in and not a real message, and one whose reference times are
  invalid under VERIDONE's schema. They are named in
  [external_manifest.json](../experiments/E004/external_manifest.json).
- BFCL's Java, JavaScript, memory, web search and multi-turn files.

## What this is not

E004 results will not be AgentDojo or BFCL scores. They use adapted cases, a different question and a different
harness, and must not be compared with either leaderboard.

## Reproduce

```bash
python benchmarks/e004_external.py fetch
python benchmarks/e004_external.py verify
```

`build` refuses to overwrite the frozen files.
