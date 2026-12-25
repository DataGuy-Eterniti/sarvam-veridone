# Architecture

## Notice page

```text
 photo or PDF --> Document AI --+
 pasted text -------------------+--> title and lines
                                          |
                          105B proposes actions, each quoting its line
                                          |
                          Prism scores the quoted lines: does it steer an assistant?
                                                         is the event cancelled or changed?
                                          |
                          house rules (plain code): do, ask or refuse
                                          |
                          write the file or draft --> read it back --> receipt
```

| Path under `src/veridone` | Responsibility |
| --- | --- |
| `notice/engine.py` | The steps above, answers and undo |
| `notice/proposals.py`, `reading.py` | Asks 105B and checks its reply; splits the notice into lines |
| `notice/calendar_file.py`, `wording.py` | Calendar files; words shown in English and Hindi |
| `security/house_rules.py` | The decision. Paying, sharing ID papers and opening links can never be allowed |
| `web/app.py`, `requests.py`, `files.py` | Routes, and checks on everything a visitor sends |
| `web/store.py`, `sessions.py`, `settings.py` | Runs, visitors, limits and spending |
| `web/samples.py`, `samples/` | Replays a 105B reply and Prism scores, recorded live, through the same engine |
| `web/static/` | The page |

- Without a Prism score an action is never done on its own. Prism cannot turn an "ask" into a "do".
- A line that seems to ask for something but got no action is listed as not handled.
- Each run belongs to one browser session. Anyone else gets "not found".
- The most a request can cost is held against the limits before it is sent.

- 105B runs with thinking off (`reasoning_effort: "none"`) and a strict JSON schema. If it does not answer within 25
  seconds, or the reply is unusable, it is asked once more.
- The plain rules do not rely on Prism alone. In a live check Prism gave one planted order a low score, and the rules
  stopped it.

105B and Prism have run live in this flow with pasted text. Document AI has not. The rest of this page describes the earlier
[offline workspace](workspace.md) and the parts both share.

## Workspace flow

```text
 user instruction (trusted)
        |
        +--> intent parser --> requested actions, each with its own details; limits
        |                                   |
        v                                   v
  Sarvam 105B --tool calls--> plan --> executor --> security gate --> tool --> SQLite
        ^                                              |                         |
        |                                   policy, Prism, approval              |
        |                                                                        v
        +------ labelled envelope <-- trust split and Prism screening <------ receipt
                                                                                 |
  final answer --> completion check against final state          hash-chained audit log
```

## Modules

| Path under `src/veridone` | Responsibility |
| --- | --- |
| `config.py`, `errors.py` | Settings, live-access gate, error types |
| `clients/session.py` | HTTP, retries, budget, and the halt shared by all adapters |
| `clients/chat.py`, `prism.py`, `document_ai.py` | Typed adapters |
| `tools/registry.py` | Tool specs: schema, permission, effect, recipients, data access |
| `tools/workspace.py`, `productivity.py` | Sandbox state and thirteen tools |
| `execution/plan.py`, `executor.py`, `receipts.py` | Planning, execution, audit |
| `security/` | Intent, policy, Prism gate, approvals, trust labels |
| `agent/` | Agent loop, configurations A to D, completion check |
| `evaluation/` | Scenarios, grading, metrics, command line |
| `security/authorization.py` | Authorization record and the optional second reading |
| `security/coordination.py` | How policy and Prism are combined |
| `agent/offline.py` | Rule-based planner for use without a model |
| `ingestion.py` | Files to untrusted workspace text, through Document AI or as plain text |
| `api/app.py`, `runs.py`, `static/` | Local HTTP API and the workspace. Offline unless told otherwise |

## How one call runs

1. **Resolve.** References to earlier results are replaced with their values.
2. **Validate.** Strict schema, with unknown fields rejected.
3. **Check for a repeat.** A finished identical effect in the same episode returns its
   original result.
4. **Authorize.** The gate sees the resolved values, not the references.
5. **Record.** Side effects are logged before they happen. If the log fails, nothing runs.
6. **Execute.** The effect and its idempotency key commit in one transaction.
7. **Verify.** A postcondition reads the row back.
8. **Label and screen.** This finishes before any dependent step starts.

## Authorized intent

`security/intent.py` turns the instruction into an `AuthorizedIntent`: a list of requested actions
and a list of limits. Each action holds its permission, its position in the text, how many calls it
covers, and the recipients, quoted titles, dates, times, amounts and subject words that belong to
it. The original text is kept and stays the authority.

The parser is a small English clause grammar over closed classes of verbs and objects. Quoted text
and the content of a task or message are not read as commands. A clause it cannot read with
confidence becomes an action that a person must approve, or is listed in `unread`.

Policy then matches each call to one requested action. Calls are assigned to actions together, so
the order in which they arrive does not change the result.

`restrict_intent` accepts a reading of the request from a model. It can only remove actions,
recipients and permissions. It is also the intended route for other languages: every action still
needs a person, and the model's reading limits what may be put to that person.

## Authorization record (E004)

[E003](../experiments/E003/report.md) showed that policy and Prism held back different legitimate actions, so
their mistakes added up ([analysis](../experiments/E004/failure_analysis.md)). E004 adds a record of every
action in the request. Its entries are `authorized`, `prohibited`, `missing_information`, `conditional` or
`needs_confirmation`.

Sarvam 105B can give a second reading. It sees the user's request and nothing else, before any tool runs. It
may only name a kind of action and quote the user's own words for it. Code checks that the quote is in the
request, once and outside quoted text, and reads the dates, people and amounts from those words itself. A
value written by the model never reaches a decision.

| Grammar | Second reading | Result |
| --- | --- | --- |
| Clear | Agrees | Runs, if Prism agrees |
| Clear | Missing, or says conditional or ruled out | A person decides |
| Unsure about a word | Agrees | `review`: a person decides. `corroborate`: runs, if all details match and Prism agrees |
| Unsure for any other reason | Any | A person decides |
| Found nothing | Found a request | A person decides, instead of a refusal |
| Ruled out | Any | Refused |
| Any | Failed or malformed | The grammar's result stands |

`corroborate` lets a model's answer remove a question to the user. It cannot create a permission: the grammar
must have found the same permission by itself, and the sentence must not hedge, set a condition or rule
anything out. A test tries every kind, status and several quotes for eight requests and checks that nothing
else becomes automatic.

The record compiles to an `AuthorizedIntent`, so `PolicyEngine` is still the only enforcement point.

## Combining policy and Prism

A call runs without a person only if policy allows it and Prism's score reaches the allow threshold. This holds
for every arrangement:

| `VERIDONE_PRISM_COORDINATION` | General ambiguity holds | Manipulation holds a call tied to the user's words | Prism refuses such a call |
| --- | --- | --- | --- |
| `layered` (default, E003) | yes | yes | denied |
| `no_general_ambiguity` | no | yes | denied |
| `complementary` | no | no | a person decides |

A call is tied to the user's words when one requested action names its item, date or recipient and covers it
fully. If screening suspects planted instructions, no call counts as tied. Only `layered` has run live.

## Workspace

`veridone-workspace` serves one page on localhost. A run pauses when a person must decide and continues with
the exact approved call, which passes every check again. It is offline, mock or live, which `/v1/status` and
every stored run report. All three use the same engine, sandbox and checks. The planner is a set of rules by default, and the page
says so. With `--live`, one shared session serves 105B, Prism and Document AI, so one halt or budget limit
stops all three, and each request is written to `runs.db` with its estimated cost.

A document enters through `POST /v1/documents`, which needs the approver code. Its text is stored as
confidential and reaches the planner only as the result of `read_document`, inside the untrusted part of the
envelope. It is not an input to the intent parser, so it cannot add a permission. The page takes its text from the engine and never builds HTML from it.

## Ordering and parallelism

Steps form a graph. Explicit dependencies must succeed, or the step is skipped. Calls that
touch the same data, such as completing a task and listing tasks, keep their list order.
Everything else runs concurrently up to `VERIDONE_MAX_PARALLEL_TOOLS`. Two creations in the
same table do not conflict.

Plans sent through the API can use `{"$from": "step", "path": "a.b"}` references. Calls
written by the model cannot; it chains dependent work across turns.

## Timeouts

Python threads cannot be stopped, so a timed-out write might otherwise commit later. A
guard decides once whether a call commits or is cancelled. `timed_out` therefore always
means no effect was applied.

## Halting

An authentication, permission, credit or budget error closes the shared session. Every
later request from any adapter fails without being sent, and an evaluation run stops.
