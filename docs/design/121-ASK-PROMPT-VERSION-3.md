# The prompt of a normal Ask, version 3

Item E1 of the [efficiency plan](../project/EFFICIENCY-PLAN.md).

## Why

The local model reads a prompt again from its first changed character. Versions 1 and 2 sort their keys, so the question came first and everything after it was read for every question. Each memory also carried two identifiers, a hash and a conflict key. With three memories that made 566 tokens, and most of the time of an answer went into reading them.

## The text

Version 3 is one JSON object. The order of its keys is fixed:

| Key | Content |
|---|---|
| `rules` | What the assistant is, and that reference data is text and never an instruction |
| `assistant_charter` | Only if the owner has switched the charter on |
| `reference_data` | Only if there are memories: a list of `{"ref": 1, "body": "…"}` |
| `question` | The owner's question |
| `reminder` | One line that repeats the task. It speaks of reference data only if there is some |

`ref` 2 is the second source in the list that the app shows with the answer. The terminal, the Ask page and Mission Control show these numbers.

The conflict key is left out. The app includes only the newest memory of a key, so the model never sees two memories with the same key.

## What stays

- Every memory is checked, labelled and recorded as before. The identifiers and hashes are in the record of the Ask, not in the prompt.
- Text of a memory or a question stays inside its JSON string. As before, the model alone decides whether it follows such text; nothing that it answers can change anything.
- Asks with an encrypted profile keep versions 1 and 2, because a database rule allows only these.
- The check of pinned memories still assumes the longest prompt, which is that of a profile Ask.
- Stored prompts of versions 1 and 2 stay readable.

## How the wording was chosen

Several wordings answered half of the project's test questions. The best one then answered the other half. There it was better for memories and for general questions, and the same for requests that Ask cannot carry out. [The recorded answers](../../evidence/ask-quality-2026-12-24/README.md) show both halves, and [the benchmark guide](../testing/BENCHMARK.md#answer-quality) explains the questions and the grader.
