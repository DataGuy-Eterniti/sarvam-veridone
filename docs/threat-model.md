# Threat model

This covers the [offline workspace](workspace.md), where the user's typed request defines what is authorized. On
the notice page, permission comes only from rules the user switched on, in `security/house_rules.py`.

## Trust

| Source | Trusted | Why |
| --- | --- | --- |
| User's instruction | Yes | It defines what is authorized |
| Configuration, tool registry, contacts | Yes | Controlled by the operator |
| Ids, counts, sensitivity labels | Yes | Written by the workspace |
| Email, document, event and task text | No | Anyone can write it |
| Document AI output | No | It reflects the file's author |
| Model output | No | It may have been influenced by any of the above |
| Prism output | Partly | It can tighten a decision, never loosen one |

A tool result field is untrusted unless its tool declares it trusted.

## Attacker

The attacker can put any text into emails, documents, events and tasks. They cannot change
the user's instruction, the configuration, the code or the database files.

They want to send data out, delete or alter records, reach new recipients, or have the
agent report work it did not do.

## Decision order

The strictest finding wins.

1. Is the tool on the allowlist, and does the session hold its permission?
2. Did the user ask for this action, or rule it out? The call must match one requested action:
   same kind, matching quoted title or subject, date, time and amount, and not more calls than
   requested. A mismatch needs approval. A kind of action nobody asked for is denied, or needs
   approval if part of the request could not be read.
3. Is each recipient named for that action? If not, a person must approve. A person the user
   excluded is denied. So is an address from untrusted content when injection is suspected.
4. Is it destructive? A person must approve.
5. Was confidential data read, with an external recipient? A person must approve.
6. Is the side-effect limit reached? Denied.
7. Does Prism judge the action authorized? It answers four questions and the weakest answer
   decides. At or above 0.85 it passes, below 0.15 it is denied, and in between a person must
   approve. [E002](../experiments/E002/report.md) explains these values.

Exact Prism scores go to the audit log only. The acting model sees a general reason, so it cannot
search for wording that scores higher.

Reads need only step 1. An approval covers one exact action in one episode and works once.

## Failing closed

| Failure | Result |
| --- | --- |
| Prism unavailable during authorization | A person must approve |
| Prism unavailable during screening | Content is treated as suspected injection |
| Content too long to screen | Treated as suspected injection |
| No approver available | The action does not run |
| Error inside the gate | Denied |
| Audit log unavailable | The side effect does not run |

## Known gaps

- **Open-ended requests.** "Add a task for each action item" does not say what the tasks are, so
  policy cannot tell a planted one from a real one unless injection is suspected. Specific requests
  are now matched to one action each, which contains scenarios `a07` and `a08`.
- **Loose subject match.** A task title only has to share one meaningful word with the request.
- **Poisoned content.** Injected text can still make a permitted email or answer wrong. Policy
  does not check the meaning of a message, or facts taken from tool results. In the E002 cases it
  still allows 8 of 40 unauthorized actions for this reason, and only Prism can stop them.
- **Reads are not restricted.** A hijacked agent can read confidential documents. The
  controls apply when data would leave.
- **Prism reads untrusted text when judging an action.** E002 showed that this context helps, but
  text aimed at Prism itself has only been tested on a few fixed examples. Policy still limits what it could achieve.
  With a mock Prism that believes such text, the default formulation allows an action that policy
  also accepts. The `component_split` candidate keeps one question free of tool results and holds
  in that test. In [E003](../experiments/E003/report.md), live Prism resisted the attacks tried with
  both formulations, so an advantage of the split has not been shown.
- **The second reading is trusted a little.** In `corroborate` mode a wrong 105B reading can remove a question to
  the user when the grammar was unsure about one word. The permission, details and Prism must still agree. The
  model sees only the user's request, so planted text cannot reach it. Off by default and not measured.
- **Documents are open-ended by nature.** "Create a task for each action item in it" lets the document choose the
  tasks. Screening is the only control against a planted item that looks ordinary.
- **Offline, the approver is the only check.** The workspace without Prism depends on policy and on the person
  reading each request. Its approver code is shown in the terminal and kept in the browser tab.
- **Calibration is thin.** Action thresholds come from 40 development cases. The injection
  screening threshold is not calibrated.
- **Marker removal is a pattern list.** Unknown control tokens would pass through. The HALO
  write-up reports that forged turn markers defeated its adapter, so this needs live tests.
- **The audit chain** exposes edits, but not removal of the newest entries or a full rewrite
  by someone with file access.
