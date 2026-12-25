# Canonical memory interfaces

The configured Ask API exposes `/v2/memory` alongside the compatible `/v1`
surface. Use the existing scoped CLI token or paired browser session; owner,
project, Host/Origin, CSRF and transaction reauthorization still apply. No
provider call is needed for memory operations. The old running demo does not
automatically gain routes from a newer source checkout.

Pairing now installs one HttpOnly, SameSite=Strict application-path cookie so
the same scoped session reaches both API versions. Re-pair a browser that still
has the older `/v1`-only cookie to use `/v2`. Pairing removes that legacy path;
logout revokes the database session and clears both current and legacy paths.
Exact Host/Origin, CSRF, expiry and owner/project checks still apply at each API
route. Test with `uv run --frozen pytest tests/integration/test_browser_v2_session.py`;
it uses a real cookie jar and synthetic PostgreSQL, without inference.

POST `/v2/memory` accepts the normal bounded memory fields plus an explicit
integer `schema_version: 2`. `label` must be PUBLIC, INTERNAL, CONFIDENTIAL or
RESTRICTED. PRIVATE and UNKNOWN are rejected. The response gives the new item,
source, revision and row-version references, with schema version 2.

[`panestria memory`](../user/MEMORY.md) offers these routes to an owner as
commands. It needs the running app and its token, and no database address.

GET `/v2/memory` lists the caller's memories, the newest text first, suppressed
and ended ones too. `limit` is 1 to 20. `item_id` may be the beginning of an item
id, or of the source id that an answer names. `next_cursor` goes into `before` for
the next page; it is a revision id, and a revision never moves, so a correction
between two pages repeats nothing. Each entry has all fields that a correction
must send again, because a correction replaces the whole document.

GET `/v2/memory/search?q=...` and `/v2/memory/{item_id}` return canonical primary
labels and source classification lineage. An old PRIVATE source appears as
RESTRICTED, with PRIVATE retained as `classification.original_label` in the
audit metadata. `/v1` source/history representations keep the original labels.
Neither view grants cloud permission or changes an old source/attempt identity.

The history of a suppressed memory comes without its texts, in both versions:
`body` and the digests are null, and `text_omitted` is true. `include_text=true`
asks for them. A digest goes with its text, because a short text can be guessed
from it. `panestria memory show` asks for them: its user named that memory.

A purged memory has no texts at all. Its history has the state `PURGED`, no
revisions, and who purged it and when. In the list it appears only under
`purged`, for an `item_id` that names it.

Correction and review routes:

- POST `/v2/memory/{item_id}/correct`: `expected_version`, version-2 `document`,
  and optional `review_id`.
- POST `/v2/memory/{item_id}/privacy-review`: the same expected version/document,
  without a supplied review ID. The preview shows the effective old class and
  preserves the original legacy value separately.
- POST `/v2/memory-reviews/{review_id}/decision`: the exact `effect_digest` and
  `approve` or `deny`. A decision alone does not apply a correction.
- POST `/v2/memory/{item_id}/suppress` and `/unsuppress`: the exact
  `expected_version`.

- GET `/v2/memory/{item_id}/purge`: what a purge would delete now, in numbers,
  and the ids of other memories with the same words. It changes nothing.
- POST `/v2/memory/{item_id}/purge`: the exact `expected_version`. Irreversible.
  The answer has the numbers of what was deleted and `old_copies_removed`.

A change that waited for another one of the same item is refused with
`version_conflict`, and nothing is written.

## Purge

[The guide](../user/MEMORY.md#delete-for-good) says what an owner gets. This is
how it works.

- One function in the database, `panestria.purge_memory` (migration 0045), does
  all of it. It is SECURITY DEFINER with a fixed search path, takes the owner and
  the project with the item, and only its owner may call it, unless it is granted. The
  triggers that keep rows immutable stay in force. They let a change through only
  while the transaction has written a tombstone, and only for rows of that memory
  or for digests.
- `memory_tombstone` has the item id, the ids of the sources, the counts, the
  owner and the time. It has no text, no key and no digest of a text. For a note
  from a Build it keeps the address of the Build, so that the same note is not
  imported again.
- Digests go too: of the texts, of the prompts that had them, of the answers to
  those prompts, and of records that contain one of these digests. A short text
  can be guessed, and its digest confirms the guess. A receipt then has zeros or
  null in their place, and `response_digest_mode` is `OMITTED_PURGED_MEMORY`.
- The route works in two transactions. The first suppresses the memory. From then
  on no question uses it, so no question waits for the second, which deletes. If
  the second fails, the memory stays suppressed, and the request can be repeated.
  An answer that is being written with the memory ends normally, without a digest.
- A repeated request deletes nothing more and gives the same answer. It is also
  the way to try the last step again: `VACUUM FULL` of the tables with texts, on a
  connection of its own. `old_copies_removed` is false if another transaction can
  still read the deleted rows, or if there was no time. Rows with digests get a
  plain `VACUUM`.
- PostgreSQL also keeps samples of column values for its planner. Migration 0045
  turns that off for columns with texts or digests.

Lowering an effective class requires that exact one-use owner review. A v2
review cannot be consumed by a similar v1 document. Old PRIVATE is effectively
RESTRICTED when comparing downgrades. New contexts derive canonical classes;
missing/unknown provenance denies. Existing private pending packs keep their
original bytes/hash and are checked using restrictive effective semantics.

All four classes can be processed locally under the existing policy axes.
Current cloud policy and SDK defaults permit only PUBLIC. INTERNAL and
CONFIDENTIAL need future separately versioned class-specific grants; the legacy
allow_private_cloud flag cannot grant them. Restricted, unresolved legacy and
unknown inputs do not go to cloud providers or automatic fallback.

Migration 0019 changes active label constraints without rewriting rows. Once
INTERNAL/CONFIDENTIAL records exist, downgrade refuses to discard or relabel
them. Use forward repair or an explicitly reviewed compatible backup.

Run affected checks from this candidate checkout with Docker available:

```bash
uv run --frozen pytest tests/integration/test_canonical_memory_v2.py \
  tests/integration/test_classification_ledger.py \
  tests/integration/test_memory_api.py tests/integration/test_memory_restore.py \
  tests/integration/test_memory_list.py tests/integration/test_memory_cli.py \
  tests/integration/test_memory_guide.py
```

These use disposable databases and synthetic data. Required live provider,
host, phone and owner-trial checks remain separate. Classification progress is
not encrypted-profile enablement or full MVP acceptance.
