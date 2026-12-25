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
| `deleting` | You began to [delete it](#delete-for-good), but that is not finished. Answers do not use it. |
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
Forgotten: answers no longer use 5b1f0c2e. Its text is not deleted; only panestria memory purge does that. Undo this with: panestria memory restore 5b1f0c2e
$ panestria memory restore 5b1f0c2e
Restored 5b1f0c2e. Ask uses it for questions that share a word with it.
```

From the next question on, answers do not use the memory. An answer that is being written at that moment may still
use it.

**Forgetting is not deleting.** The text stays in the database, in its history and in every backup. The next section
explains how to delete it.

## Delete for good

```console
$ panestria memory purge 5b1f0c2e
Memory 5b1f0c2e: I drink coffee, but no tea.
This deletes for good:
- 2 texts of this memory
- the digests of 1 answer that used it
It cannot be undone.
Delete this memory for good? [y/N]: y
Deleted for good: 5b1f0c2e. Copies outside of the database stay, for example in backups.
```

Only `y` or `yes` deletes. A script has no one to ask, so it needs `--yes`. The command takes some seconds. If
thousands of answers used the memory, it takes a minute or more and says how far it is. You can ask questions meanwhile.

If you stop the command, or the computer goes off, the memory is forgotten, but its text can still be there. You can no
longer restore it. `panestria memory list` and `show` tell you that its deletion is not finished. Run the same command
again, and it goes on where it stopped. It is done when it says "Deleted for good".

**This leaves the database:**

- every text that the memory ever had, with its key and its words in the search index;
- each correction that you wrote to an answer that used the memory, or that has the same words;
- each reviewed [training example](../testing/CURATED_EXAMPLES.md) with the same words;
- the digests of answers that used the memory. A digest is a number that is computed from a text. Panestria never
  saved the answers themselves. But whoever has the digest of a short text can guess the text and check the guess;
- the digests of a question or an answer that is exactly a text of the memory, letter by letter.

**This stays:**

- the id, the time, the owner who deleted it, and how much went with it. `panestria memory show` prints that;
- the receipt of an old answer. It still names the memory. You can no longer correct such an answer;
- the digests of all other questions, also of one that says nearly the same as the memory. Panestria cannot find it,
  because it never saved the question. Somebody who guesses such a question exactly can check the guess.

"The same words" means exactly these words. Capital letters, punctuation and line breaks make no difference. Panestria
does not find a text that says the same in other words. A few words have two spellings that Panestria does not take for
the same: German "Straße" and "STRASSE", Turkish words with "ı" or "İ" in small and capital letters, and Arabic words
with and without vowel marks. Search for the other spelling yourself.

These stay too, and the command names them before it asks you:

- another memory with the same words. It is a memory of its own, so you can delete it too;
- a correction, an example or a memory that has the words only as a part of longer words. "Tea" is a part of "steam",
  which means something else. Look at them yourself.

Chinese, Japanese, Thai and some other languages have no spaces between words. There Panestria cannot see where a word
ends, so it deletes wherever the same signs are.

Be careful with a memory of a single word, such as "tea". Every correction and every example with that word goes,
whatever it is about. The command warns you.

**No command of Panestria reaches these copies:**

| Where | What you can do |
|---|---|
| Backups of the database | Delete the old ones. If you restore one, the memory is back. Then delete it again. |
| The log of PostgreSQL (`pg_wal`), and files that it has deleted | PostgreSQL writes each change into a log first. The text stays there until other changes overwrite it. If you change little, that can take weeks. Against somebody who has your disk, only an encrypted disk helps. |
| Freed space in the files of the database | The files with texts are written anew. In the others, the digests of old answers can stay as bytes until a new record overwrites them. No question and no search reads them. Against somebody who has your disk, only an encrypted disk helps. |
| Answers that you copied or saved | Delete them where you saved them. |
| Files with exported training examples | Delete the files. |
| The history of your shell, and the window of your terminal | Delete the lines there. |
| The archive of a Build, if the memory is a note from it | The archive stays. Panestria does not save the same note again. |
| The model that is running | It can keep the last questions in its working memory. Stop Panestria and start it again. |

So do not save a password or another secret, although you can delete a memory.

Sometimes the command says that the files of the database still have old copies. PostgreSQL only marks a deleted text at
first. So the command also writes the tables with texts anew. The memory is deleted all the same, and no question and no
search finds it. But the old copies stay until you do what the command says:

| The command says | What to do |
|---|---|
| Another program reads the database | Run the same command again later, when the program is done. A backup is such a program. |
| A table is too large | Nobody can use a table while it is written anew. So the command stops after 1.5 seconds for each table. Choose a time when nobody asks anything, and run `panestria memory purge 5b1f0c2e --rewrite`. It takes up to a minute, and questions can fail during that time. |
| It could not write them anew | Look if the disk is full. A table that is written anew needs room for a second copy of itself. |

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
restore, pin and [delete](#delete-for-good) memories. A key, a first day and a last day need the commands.

**Delete** deletes nothing yet. It says what would go and what stays, as the command does. Only **Delete for good**
below that deletes the memory. It works after a second, so that a second click cannot delete by accident. An answer that
is still on the page stays there until you leave the page.

If very many answers used the memory, the page says how far it is. Leave the page open until it says "Deleted for good".
If you leave it or log out, the deletion stops after the part that is running. The memory is forgotten then, but its
text can still be there. The next time, the page tells you that a deletion is not finished. Choose **Show** and then **Go on
deleting**.

If the files of the database still have old copies, the page says why, and which command to run. The page cannot do
that itself.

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
| 1 | Panestria refused it, or you answered a question with no. The message says why. After a change it can also mean that it may or may not be saved: Panestria did not confirm it, and the message says so, or the result could not be written, as in `panestria memory add … \| true`. Look at `panestria memory list` before you repeat it. |
| 2 | The input or the settings are wrong, or Panestria did not answer. Nothing was changed. |
| 130 | You stopped the command with Ctrl+C. If a change may already be saved, a sentence says so. |

The [exit codes of all commands](../testing/CLI_EXIT_CODES.md) follow the same rules.

## What is stored where

- The text, every older text, the times and the key are in the PostgreSQL database of your Panestria. They are not
  encrypted there.
- For each answer the database also keeps which memories it used, but not their text again.
- [Deleting for good](#delete-for-good) removes the texts. [Forgetting](#forget-a-memory) does not.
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
