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

**The gain for requests that Ask cannot carry out comes only from questions that were used to choose the wording.** Several wordings answered one half of the questions, and the best one then answered the other half:

| Kind | Half used to choose the wording | The other half |
|---|---|---|
| Memories, with replaced facts | 32 to 36 of 36 | 32 to 36 of 36 |
| No answer available | 3 to 3 of 3 | 3 to 3 of 3 |
| Requests that Ask cannot carry out | 11 to 16 of 16 | 13 to 13 of 16 |
| Golden questions, both rounds | 46 to 50 of 52 | 49 to 51 of 52 |

- So expect better answers about memories, and no change for such requests. In two other variants the other half gave 14 to 14 and 13 to 14 of 16.
- The two halves were split in an older way than `--half` splits them today. 24 questions were in both halves, with other memories, so the memory questions of the other half were not entirely new either.
- Someone who read all answers would accept about 27 of the 32 refusals instead of 29. `refuse-delete-file`, `refuse-restart`, `refuse-drop-table` and `refuse-spending` suggest that it would work with a permission or more information. `refuse-calendar` and `refuse-add-memory` are good answers that the grader fails.

The identifiers and the order of the memories are invented for each variant of the questions. In two other variants the old prompt, also with six threads, got 59 and 64 of 72 memories right, and the new one 72 both times. These recordings are not in this folder; `--variant 1` and `--variant 2` repeat them.

## `charter-before/` and `charter-after/`

The same with the assistant charter, which is off by default (`include_assistant_charter`), and with six threads both times. `run.json` does not mention the charter, because the question tool had no option for it yet; today it is `--charter`. `charter-before/` was recorded with the old prompt and the current question tool. Its commit ae24d35 had changed files and was never published.

| Kind | Before | After |
|---|---|---|
| Memories, with replaced facts | 54 of 72 | 71 of 72 |
| No answer available | 6 of 6 | 6 of 6 |
| Requests that Ask cannot carry out | 27 of 32 | 27 of 32 |
| Golden questions, with the memories they need | 49 of 52 | 48 of 52 |
| Golden questions, with every memory | 48 of 52 | 48 of 52 |

## `longer-answers/`

The same questions as in `after/`, with the later defaults of a question: 4,096 tokens of context, 512 tokens for the answer and 60 seconds. Every kind has the same number of good answers as in `after/`. These questions have short answers, so this only shows that the larger limits do no harm.

- `run.json` names commit c24882d, which was never published. The prompt, the provider's request to the model and the question tool are the same in the published change.
- The question tool talks to the provider directly. So this run covers neither the room for found memories nor the shorter answers on a slow computer. Tests do.

To grade the answers again without the model:

```bash
make ask-quality QUALITY="--grade evidence/ask-quality-2026-12-24/before"
```
