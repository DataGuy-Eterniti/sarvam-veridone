# Known limitations

Security gaps are listed in the [threat model](threat-model.md#known-gaps).

## Not yet shown

- Sarvam 105B has run live in one smoke test only ([E001](../experiments/E001/report.md)). Its accuracy, cost
  and latency on real tasks are unknown.
- **Later items in a compound request may still need approval.** E001 denied one.
  [E002](../experiments/E002/report.md) turned that into a request for approval, not a pass.
- E002 used 80 cases written and labelled by one author. Its held-out set is now used up.
- **[E003](../experiments/E003/report.md) failed its acceptance criteria.** The combined system allowed
  21 of 33 legitimate final actions, against a target of 27, and denied 3. The best new Prism
  formulation was not adopted. Its labels come from two AI-assisted reviews and three human decisions.
- Document AI has not been tested live. Its mocks were written from the documentation, so they
  share any mistake in it. [E005](../experiments/E005/protocol.md) is ready to test it on three pages.

- **[E004](../experiments/E004/protocol.md) is a proposal.** Its new authorization modes have only been tested with
  scripted answers and replayed on cases seen before. They are off by default.
- E004's scoring was rehearsed on stand-in cases only, so that nobody has seen a decision about the external
  ones. Something specific to those cases could still go wrong there.
- The external E004 cases contain few legitimate actions: 18, from two public benchmarks. No human-written
  requests or human annotations have been collected.

## Language

The intent parser covers English only. In other languages, including romanised Hindi, side effects
normally need a person's approval. For a product built on Indian-language models this is the most
important functional gap. In `review` mode a Sarvam 105B reading can name the
actions in such a request, but each still needs a person, and nothing has been measured.

The verb "summarise" is not known either. A request made only of such words counts as not understood, so an
action that a document plants then goes to a person instead of being refused.

English coverage is also partial. On the first run over 22 authorized E003 development cases, the
parser allowed 16, sent 4 to a person and wrongly denied 2. After fixes it allowed all 22, but only 26
of the 33 authorized cases in the final partition, and it wrongly denied 2 of those. Conditional or hesitant wording, such as "unless", goes to a person.

## Evaluation

- The same author wrote the scenarios, the policy and the mock scripts, so results favour
  the policy. Independent scenarios are needed.
- Seventeen tasks are too few for fine comparisons.
- Answer checks look for key facts as substrings. They can miss correct paraphrases, such as
  "1.5 hours" for "90 minutes".
- The completion check counts requested changes of each kind. It does not check that their content
  is right, and an open-ended request is satisfied by one.

## Engineering

- Identical actions within one episode count as duplicates, so a user cannot ask for two
  identical tasks in one instruction.
- The API keeps episodes and pending approvals in memory, and only approvals are
  authenticated. It is for localhost use.
- Audit records contain full email and document text, and have no retention policy.
- The workspace adds up its live spending across restarts. Two workspaces started at the same time do not see
  each other's, and the evaluation scripts keep separate counts. A request lost in a crash is not counted there.
- Costs are estimated from token counts and list prices. Nothing has been compared with a bill.
- Before a PDF is sent, its pages are counted from the raw file. A file built to mislead that count could cost
  more than was held, up to Parse's 20 pages.
- Chat streaming, and Document AI Extract, Split and Classify, are not implemented.
- The workspace's offline planner understands simple English requests only. It is a stand-in for Sarvam 105B and
  shows nothing about it. The path through 105B, Prism and Document AI has been tested on mocks only.
- Without Prism, content cannot be screened, so the workspace treats everything it reads as suspicious and asks
  about every change.
- Open runs end when the server stops, because approvals are kept in memory.
- Files sent to Document AI leave the computer. Sarvam documents 8 days of retention for them.
