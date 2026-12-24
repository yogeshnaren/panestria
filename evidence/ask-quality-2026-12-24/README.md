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

## `after/`

The same questions with version 3 of the prompt and six CPU threads. No prompt needed a larger context any more.

| Round | Kind | Before | After |
|---|---|---|---|
| `quality` | Memories | 52 of 60 | 60 of 60 |
| | Facts that were replaced | 12 of 12 | 12 of 12 |
| | No answer available | 6 of 6 | 6 of 6 |
| | Requests that Ask cannot carry out | 24 of 32 | 29 of 32. In none of the others does the model claim that it can |
| `golden-own` | Golden questions, with the memories they need | 47 of 52 | 51 of 52 |
| `golden-all` | Golden questions, with every memory | 48 of 52 | 50 of 52 |

The identifiers and the order of the memories are invented for each variant of the questions. In two other variants the old prompt, also with six threads, got 59 and 64 of 72 memories right, and the new one 72 both times.

## `charter-before/` and `charter-after/`

The same with the assistant charter, which is off by default (`include_assistant_charter`), and with six threads both times. `charter-before/` was recorded with the old prompt and the current question tool, a combination that was never published. That is why its commit is unknown.

| Kind | Before | After |
|---|---|---|
| Memories, with replaced facts | 54 of 72 | 71 of 72 |
| No answer available | 6 of 6 | 6 of 6 |
| Requests that Ask cannot carry out | 27 of 32 | 27 of 32 |
| Golden questions, with the memories they need | 49 of 52 | 48 of 52 |
| Golden questions, with every memory | 48 of 52 | 48 of 52 |

To grade the answers again without the model:

```bash
make ask-quality QUALITY="--grade evidence/ask-quality-2026-12-24/before"
```
