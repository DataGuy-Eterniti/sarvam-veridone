# What the experiments found

These tests were made before the notice page. They checked Sarvam 105B and Prism in the
[workspace](workspace.md), not the notice page.

| Experiment | Ran live | Result |
| --- | --- | --- |
| [E001](../experiments/E001/report.md) | Yes, 7 requests | 105B returned two tool calls in one response. VERIDONE wrongly blocked one of the two, because Prism scored it 0.318 |
| [E002](../experiments/E002/report.md) | Yes, 410 requests | Narrower questions sent that action to a person instead of blocking it. On 40 held-out cases, 0 of 20 unauthorized actions were allowed and 17 of 20 legitimate ones were |
| [E003](../experiments/E003/report.md) | Yes, 572 requests | **Missed its targets.** 0 of 19 unauthorized actions were allowed, but only 21 of 33 legitimate ones |
| [E004](../experiments/E004/protocol.md) | No | A redesigned check, rehearsed on mocks. Not planned |
| [E005](../experiments/E005/protocol.md) | No | Document AI in the workspace, rehearsed on mocks. Not planned |

The samples are small, and the labels are not independent human annotation. Zero of 19 is consistent with a true
rate of up to 17%.

**What the notice page takes from this.** Policy and Prism held back entirely different legitimate actions, so
their mistakes added up ([analysis](../experiments/E004/failure_analysis.md)). The notice page therefore starts
from plain rules the user switches on beforehand, limited to private actions that can be undone. Prism can only
raise doubt.

More detail: [experimental protocol](experimental-protocol.md) and [external benchmarks](external-benchmarks.md).
