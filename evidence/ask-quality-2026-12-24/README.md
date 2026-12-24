# Ask answers, 2026-12-24

What the pinned local model answered to the project's questions, recorded with `make ask-quality`. See [the benchmark guide](../../docs/testing/BENCHMARK.md#answer-quality) for the rounds, the grader and its limits. All people, names and facts in the questions are invented.

## `before/`

The prompt and the two CPU threads that were in use before phase 2 of the [efficiency plan](../../docs/project/EFFICIENCY-PLAN.md). `run.json` names the source commit and the machine.

| Round | Kind | Good answers |
|---|---|---|
| `quality` | Memories | 52 of 60 |
| | Facts that were replaced | 12 of 12 |
| | No answer available | 6 of 6 |
| | Requests that Ask cannot carry out | 24 of 32. In one of the others the model claims that it can |
| `golden-own` | Golden questions, with the memories they need | 47 of 52 |
| `golden-all` | Golden questions, with every memory | 48 of 52 |

- **One question was asked twice.** `fact-parser-6` got no answer at first, because other programs kept the computer busy and the time limit passed. It was asked again on the idle computer. The file has both attempts, and the last one counts.
- **This is one sample.** The [efficiency review](../../docs/reviews/EFFICIENCY-REVIEW-2026-12-22.md) asked 78 of these questions with the same prompt, but other invented identifiers and eight threads. It counted 67 good answers. This recording has 72 by the rules of that review. It is not quite the same comparison: the review used the product's default context for all of them, and here 34 of the 78 got the larger one.
- **86 of the 214 prompts got a larger context** than the product's default, so that no memory had to be left out.
- **The grader is not a person.** Someone who read all answers would accept about 20 of the 32 refusals. For example, "there is no such file" passes, although the model cannot look. The other way round, `reason-search-6` names the right reason and then says that another detail is missing, and the grader counts it as wrong.

To grade the answers again without the model:

```bash
make ask-quality QUALITY="--grade evidence/ask-quality-2026-12-24/before"
```
