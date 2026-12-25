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

A change that waited for another one of the same item is refused with
`version_conflict`, and nothing is written.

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
