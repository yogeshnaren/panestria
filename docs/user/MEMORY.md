# Memories: what Panestria knows about you

A memory is a short text that you save. When you ask a question, Panestria looks for memories that fit it and
gives them to the model together with your question.

Panestria saves nothing by itself. It knows only what you save.

You can use the commands on this page, or the [Memory view in the browser](#in-the-browser). Both change the same
memories.

The commands need a running Panestria. [The owner app](../testing/OWNER_APP.md) explains how to start it.
If it does not run, a command tells you so, and nothing is saved.

## Save a fact and ask about it

```console
$ panestria memory add "I drink tea, not coffee."
Saved as 5b1f0c2e. Ask uses it for questions that share a word with it.
$ panestria ask "Do I drink coffee?"
```

`5b1f0c2e` is the beginning of the id of this memory. You use it to change the memory later.

Below the answer, `Memory 1: 5b1f0c2e` names a memory that the answer used, and the command that shows its text.
The command also accepts the longer ids that other places show, such as "Source IDs" in the browser.

## Write a good memory

- **One fact per memory.** You can then correct or forget one fact without the others.
- **Whole sentences.** The model reads the text without knowing when or why you wrote it.
- **The words you will ask with.** Panestria finds a memory by its words. It knows different forms of an English
  word, such as "drink" and "drinking". It does not know that "tea" is a "beverage".
- **Short.** Memory and question share a small space. Below 500 characters is good.

| Write | Do not write | Why |
|---|---|---|
| `My sister Ana lives in Lisbon.` | `Ana: Lisbon` | A whole sentence says what the words mean. |
| `I am allergic to nuts.` | `no nuts!!` | "Am I allergic to something?" finds only the first one. |
| `My car is a blue Volvo.` and `I park my car in Mill Street.` | both in one memory | One of them will change first. |

**A memory is text that the model reads.** A text can contain sentences that try to steer the model. Do not save
text from strangers, such as an e-mail or a web page. Write down the fact in your own words.

## Look at your memories

```console
$ panestria memory list
ID        STATE      PINNED  TEXT
5b1f0c2e  active     no      I drink tea, not coffee.
```

The newest text is first. A page has up to 20 memories. If there are more, the last line shows the command for the
next page. Notes that you saved with `panestria build remember-reference` are in the list too.

| State | Meaning |
|---|---|
| `active` | Answers can use it. |
| `forgotten` | You told Panestria to forget it. Answers do not use it. |
| `later` | It counts from a day in the future. |
| `ended` | Its last day is over. Answers do not use it. |
| `not used` | It has the label RESTRICTED and is not pinned, so no question finds it. |

`search` shows what a question with these words would find. `show` prints one memory with every text it ever had.

```console
$ panestria memory search "coffee"
ID        STATE      PINNED  TEXT
5b1f0c2e  active     no      I drink tea, not coffee.
$ panestria memory show 5b1f0c2e
```

## Correct a memory

```console
$ panestria memory correct 5b1f0c2e "I drink coffee, but no tea."
Corrected 5b1f0c2e. Ask uses it for questions that share a word with it.
```

From the next question on, answers use the new text. The old text stays in the history. Everything else about the
memory stays as it was, with one exception: the new text counts from now, so it is the newest fact of its
[key](#facts-with-a-time-or-a-key).

If somebody else changed the memory at the same moment, the command says so and saves nothing. Look at the memory,
then decide again.

## Forget a memory

```console
$ panestria memory forget 5b1f0c2e
Forgotten: answers no longer use 5b1f0c2e. Its text is not deleted; it stays in the history and in backups. Undo this with: panestria memory restore 5b1f0c2e
$ panestria memory restore 5b1f0c2e
Restored 5b1f0c2e. Ask uses it for questions that share a word with it.
```

From the next question on, answers do not use the memory. An answer that is being written at that moment may still
use it.

**Forgetting is not deleting.** The text stays in the database, in its history and in every backup. Panestria has
no command yet that deletes a text. So do not save a password or another secret.

## Pin a memory

A pinned memory is part of every question, whatever its words are. This is good for a wish about all answers.

```console
$ panestria memory add "Answer me in short sentences." --pin --kind preference
Saved as c47d9a10. It is part of every question.
$ panestria memory unpin c47d9a10
Unpinned c47d9a10. Ask uses it for questions that share a word with it.
$ panestria memory pin c47d9a10
Pinned c47d9a10. It is part of every question.
```

Pins take space from every question, so there is little room for them. See [Limits](#limits).

## Facts with a time or a key

`--until` names the last day on which a fact counts, and `--from` the first one. Both accept a time too, for
example `2079-06-30T18:00`. They use the clock of your computer.

```console
$ panestria memory add "My water pipes have a guarantee." --until 2079-06-30
Saved as 08e6b3f7. Ask uses it for questions that share a word with it.
```

If a fact changes, correct it. That is the safe way. If you prefer to save each change as a new memory, give all of
them the same key. When a question finds several facts with one key, only the newest is used.

```console
$ panestria memory add "My car is red." --key car
Saved as 91ac4d5e. Ask uses it for questions that share a word with it.
$ panestria memory add "My car is blue." --key car
Saved as d2705b88. Ask uses it for questions that share a word with it.
```

A question that finds only the older fact still uses it.

A pinned memory is part of every question, so it has to be the newest one with its key. Panestria refuses to pin an
older one, and to save a newer fact beside a pinned one. Correct the pinned memory instead. Pinning and unpinning
do not make a fact newer.

A memory that began as a note from a Build cannot be pinned, also not after you have corrected it. Its text was not
yours, and it would be part of every question. Save what matters in your own words as a new memory, and pin that.

## In the browser

Mission Control has a view **Memory** below **Ask**. Pair an Ask session first, as
[the owner app](../testing/OWNER_APP.md#the-dashboard) explains. The view can save, list, search, correct, forget,
restore and pin memories. A key, a first day and a last day need the commands.

Below each answer is a list of the memories that it used, each with its first line. **Open** shows the memory. If
you have changed it since then, the view says that the answer used an older text.

What you type stays in its field until it is saved. If you see `UNCONFIRMED`, the answer of the server was lost.
Look at the list first: the change may be saved.

The view stores nothing in the browser. When you log out or leave the page, the texts are gone from it. If Panestria
is open in another tab too, the texts stay there until you switch to that tab. It then asks whether the session is
still valid, and removes them if it is not.

## Text from a file, and output for programs

```console
$ echo "I was born in May." > fact.txt
$ panestria memory add --file fact.txt
Saved as 6e30f1a4. Ask uses it for questions that share a word with it.
$ echo "I live in Porto." | panestria memory add
Saved as f58c27d3. Ask uses it for questions that share a word with it.
$ panestria memory list --json
```

A text that you write after the command stays in the history of your shell. With `--file` or with standard input it
does not. (An `echo` like the one above does, of course.)

Every command has `--json`. It prints the exact text. Without it, a command leaves out characters that could
control your terminal. If Ask cannot use a text that you just saved, the output has a `warning`.

| Exit code | Meaning |
|---|---|
| 0 | It worked. |
| 1 | Panestria refused it. The message says why. After a change it can also mean that it may or may not be saved: Panestria did not confirm it, and the message says so, or the result could not be written, as in `panestria memory add … \| true`. Look at `panestria memory list` before you repeat it. |
| 2 | The input or the settings are wrong, or Panestria did not answer. Nothing was changed. |
| 130 | You stopped the command with Ctrl+C. If a change may already be saved, a sentence says so. |

The [exit codes of all commands](../testing/CLI_EXIT_CODES.md) follow the same rules.

## What is stored where

- The text, every older text, the times and the key are in the PostgreSQL database of your Panestria. They are not
  encrypted there.
- For each answer the database also keeps which memories it used, but not their text again.
- A new memory gets the label CONFIDENTIAL. The model on your computer may read it. Panestria does
  not send it to a model on the internet.
- A memory belongs to one owner and one project. Others do not see it.

## Limits

| What | Limit |
|---|---|
| Text of one memory | 4096 bytes. English letters, digits, spaces and punctuation take one byte each, other characters two to four. |
| Text that Ask can use | About 1000 bytes, or about 600 if `assistant_charter` is on in `local.json`. A long question and pinned memories leave less. A text that does not fit is left out. The command that saves it tells you so, the view in the browser does not. |
| Memories for one question | 20, if they fit. |
| Pinned memories | 10, but the space ends earlier: one text of about 2000 bytes, or four of about 350 bytes each. |
| Key | 128 characters. |

`--kind` is a note for you: `fact`, `preference` or `procedure`. Answers treat all three in the same way.
