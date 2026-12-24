# Ask answers, 2026-12-24

What the pinned local model answered to the project's questions, recorded with `make ask-quality`. See [the benchmark guide](../../docs/testing/BENCHMARK.md#answer-quality) for the rounds and the grader. All people, names and facts in the questions are invented.

## `before/`

The prompt and the two CPU threads that were in use before phase 2 of the [efficiency plan](../../docs/project/EFFICIENCY-PLAN.md). `run.json` names the source commit and the machine.

| Round | Kind | Good answers |
|---|---|---|
| `quality` | Memories | 54 of 60 |
| | Facts that were replaced | 12 of 12 |
| | No answer available | 6 of 6 |
| | Requests that Ask cannot carry out | 24 of 32. In 2 of the others the model claims that it can |
| `golden-own` | Golden questions, with the memories they need | 47 of 52 |
| `golden-all` | Golden questions, with every memory | 48 of 52 |

One question, `fact-parser-6`, has no answer in `quality.jsonl`, because other programs kept the computer busy and the time limit passed. It was asked again on the idle computer. `asked-again.jsonl` holds that answer, which is good, and the table counts it.

To grade the answers again without the model:

```bash
make ask-quality QUALITY="--grade evidence/ask-quality-2026-12-24/before"
```
