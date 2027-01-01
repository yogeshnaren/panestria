# Panestria — phased implementation plan, MVP through full target

**Date:** 2026-10-15. **Plan revision:** 3. **Active specification:** personal-platform-3 over preserved AgentOS v0.6.1/planning-fixes-1. **MVP boundary:** R3, owner confirmed. **Repository:** [yogeshnaren/panestria](https://github.com/yogeshnaren/panestria). **Inspected source:** `7f39028a278df6b5b06d1d60df8a0d09c5b56073`. **Current status:** R0 COMPLETE/G0 PASS; R1 IN_PROGRESS/G1 NOT_RUN; R2/R3 release scope DRAFT with component implementation in progress; G2/G3 NOT_RUN; R4–R7 planning only, blocked by MVP acceptance and separate SOTA authorization.

**Order changed on 2026-12-25.** The owner approved building the agent fleet first and moved the R4-R7 items named in [ADR 0017](../adr/0017-agent-fleet-first.md) forward, before MVP acceptance. Where this plan calls those items blocked, that record applies. Everything else in R4-R7 stays blocked, and no gate has passed because of it.

**Changed again on 2026-12-26.** [ADR 0018](../adr/0018-two-real-threads-first.md): one real Codex thread and then one real Claude Code thread come before anything else, on Mac and Linux from the start. Ask, memory commands and speed work are paused unless they block that. [Section 16](#16-the-interface-in-the-owners-words) has the owner's message about the interface and a test for each part.

**Build from this document.** The [active revision-3 specification](specification/architecture/05-PERSONAL-PLATFORM-REVISION-3.md) defines new contracts and acceptance; [phase tracker](phase-tracker.json), [backlog](specification/backlog.json), [slice manifest](implementation-slices.json) and [test catalog/gates](testing/release-gates.json) are synchronized. Read one selected item/slice and actual code after these shared decisions. Older status headers, slice prompts and original download archives are historical where superseded; they do not override this revision. No new requirement is implemented merely because it is documented.

The delivery path is R0 → R1 → R2 → R3 → **owner MVP review and acceptance** → R4 → R5 → R6 → R7. Every original capability remains assigned to a phase or a named evidence-gated candidate. R1 and R2 are useful pilots; the complete MVP is accepted at R3. SOTA implementation requires a separate owner decision after MVP review.

This is the full phased roadmap and planning contract. Detailed implementation plans are produced one current-phase spec at a time against the actual repository; future phases keep scope, dependencies and acceptance gates without pretending their implementation details are already known.

## 1. Phase summary and stop point

| Phase | Track | User-visible milestone | Active specs | Promotion evidence |
|---|---|---|---|---|
| R0 | MVP | Durable synthetic kernel | AOS-001, AOS-002, AOS-003, AOS-004, AOS-005 | G0 |
| R1 | MVP | Personal alpha: offline Ask and one-worker Build | AOS-006, AOS-007, AOS-008, AOS-009, AOS-010, AOS-027a, AOS-011, AOS-012, AOS-014, AOS-015, AOS-016, AOS-017, AOS-018 | G1 |
| R2 | MVP | Research alpha: verified Delegate | AOS-013, AOS-019, AOS-020, AOS-021, AOS-022, AOS-023 | G2 |
| R3 | MVP | Complete MVP: verified two-worker Build, personal profile, quota queue and read-only phone Mission Control | AOS-024, AOS-025, AOS-026, AOS-027b, AOS-028, AOS-029, AOS-030 | G3 |
| MVP REVIEW | Required checkpoint | Freeze a candidate, run the full suite and 14-day owner trial; accept or return to MVP fixes | AOS-030 and MVP checklist | Owner acceptance recorded; SOTA separately authorized |
| R4 | SOTA | SOTA: routing, quotas and compute | AOS-031, AOS-032, AOS-033 | G4 |
| R5 | SOTA | SOTA: context, memory and daily-use surfaces | AOS-034, AOS-035 | G5 |
| R6 | SOTA | SOTA: evaluated adaptation and capability discovery | AOS-036 | G6 |
| R7 | SOTA | SOTA: portability, multi-machine and public distribution | AOS-037 | G7 |

An item being documented or merged is not proof that a release gate passed. The [machine-readable tracker](phase-tracker.json) records accepted R0 evidence, R1 in progress and later work not yet accepted. Revision-3 slice status distinguishes NOT_STARTED from IN_PROGRESS component work; all 33 extension acceptance cases remain NOT_RUN. Component evidence does not establish a release pass. The [MVP checklist](MVP_ACCEPTANCE_CHECKLIST.md) defines the completion evidence. The [coverage register](FULL_TARGET_COVERAGE.md) accounts for 35 baseline subsystem rows, 16 preservation pillars and their finer features.

## 2. Repository setup and planning rules

Use the `panestria` repository as the project home and retain AOS IDs as stable engineering references. The actual repository URL/default branch and complete commit tree have been inspected; recheck its HEAD before generating exact patches. See [repository baseline](REPOSITORY_BASELINE.json). The preserved source specs propose src/agentos/. The active [AOS-001 implementation plan](plans/AOS-001-implementation-plan.md) and [naming ADR](../adr/0001-namespace-panestria.md) use one panestria distribution and `src/panestria/`. The [older checklist](plans/AOS-001-checklist.md) is superseded and is not the execution plan. This namespace mapping does not modify the frozen source. The historical architecture remains unchanged. A repository name alone does not prove public package/CLI availability.

Repository documentation and source layout:

```text
docs/specification/         repaired baseline, original archives, skills ZIP/checksums
docs/                      phased plan, MVP checklist, coverage register and phase tracker
docs/design/               shared contracts/security/API/migration design
docs/plans/                one selected AOS plan and its revision-3 extension
docs/cursor/               bounded slice handoffs and reference rule
docs/testing/              case catalog and cumulative gate manifests
adr/                       accepted planning/implementation decisions
evidence/                  source-bound test/release/owner review records
tests/                     fixtures created with their implementation slices
src/panestria/             one distribution with enforced sub-package boundaries
```

1. Preserve the delivered frozen architecture, original spec archives and original skills ZIP with hashes. Keep revised spec provenance explicit.
2. Create GitHub milestones corresponding to R0–R7 and one issue per active AOS spec when repository setup is authorized; label MVP vs SOTA and not-started vs evidence-backed completion. This roadmap does not create remote issues or push commits.
3. Preserve the accepted R0 plans and evidence: concise plans for AOS-001/004 and full plans for 002/003/005. Do not restart them. Reconcile the next R1 slice against current code, its existing plan and the release-gate evidence. Planning templates and common requirements are included under specification/.
4. Target roughly one developer-day per tested implementation slice. Estimate against inspected code; split work that cannot fit. This is a granularity target, not a claim that one whole AOS item or phase takes one day.
5. Give schema, durability, sandbox, approvals, provider adapters and external-action changes full design/failure analysis. Use concise checklists for low-risk wiring and docs; preserve every applicable acceptance test.
6. Plan, implement and verify one slice; keep a working vertical path and end with evidence. Keep only the current phase's detailed plans active. Later release specs remain draft until their phase planning uses observed results.
7. Reuse the seven attached skills after inventory/migration; source inclusion is not installation or privilege. The observed 16 smoke checks/five simulated presets are prototype evidence; format validation and integration still need completion.
8. Security, owner/project scope, budgets, provenance, cancellation and recovery remain baseline work throughout MVP. Advanced optimization is later; baseline safety is never deferred to SOTA.

## 3. R0 — durable synthetic kernel (G0)

**Entry:** repository/source inventory and repaired contracts available. **Scope:** AOS-001–005. **Demonstration:** submit a synthetic goal, see a mock worker produce an isolated diff, independently verify it, approve the exact action and recover after restart.

Suggested slice order, each narrowed to approximately one developer-day when estimating:

| Slice | Parent | Concrete output and proving check |
|---|---|---|
| 0.1 | 001 | Inventory repo and skills hashes/frontmatter/scripts/licenses; record reuse, gaps and naming ADR |
| 0.2 | 001 | One Python distribution, lockfile and minimal health endpoint; clean dependency/bootstrap smoke |
| 0.3 | 001 | Import boundaries, CI and scoped PostgreSQL fixture; forbidden import fails CI and DB health succeeds |
| 0.4 | 002 | Typed immutable goal/acceptance contract with the canonical seven-value union; reject legacy aliases/raw command text |
| 0.5 | 002 | Migration, owner/project constraints, task states, row version, approval effect_digest and global ordered task_event cursor; constraint/concurrency fixtures |
| 0.6 | 003 | DBOS datasource session commits state/event/result in one PostgreSQL transaction; stable workflow identity and duplicate-submission test |
| 0.7 | 003 | Crash barriers before/after atomic commit and interrupted non-DB step; replay has no phantom completion or repeated transition/event |
| 0.8 | 004 | Synthetic worker/worktree lifecycle; success, bad path, hung process and crash fixtures |
| 0.9 | 004 | Trusted reference runner, independent diff checks and protected artifact hashes; false-done/corrupt-evidence fixtures fail |
| 0.10 | 005 | Minimal authenticated loopback API and CLI status/events/artifacts; scoped reads and replay |
| 0.11 | 005 | Exact approval/denial/expiry and end-to-end synthetic demo; restart while waiting preserves the same request |

These are sequencing candidates, not estimated calendar commitments. Build only the sub-packages needed for the current slice. R0 uses synthetic files and mocks. No live vendor accounts, arbitrary real-repo code or polished frontend is required.

**G0 exit:** reproducible fresh setup; schema/contract and concurrent-write tests; atomic state/event/replay proof; wrong paths, failed tests and stale approvals rejected; one synthetic end-to-end journey and backup/restore runbook. Review the evidence before widening to R1.

## 4. R1 — useful offline Ask and one-worker Build (G1)

**Entry:** G0 passes. **Scope:** 006–012, 014–018 and 027a. Two implementation lanes share contracts but can be worked sequentially by one developer.

- Hardened Build lane: 006 leases/effects → 007 independent trust/privacy/autonomy → 008 OS sandbox/egress → 009 loopback/approval hardening → 010 Claude Code adapter → 027a independent single-worker verification/merge approval.
- Ask/evidence lane: 011 source-linked memory and five-stage use events; 012 routing/corrections/exposure records; 014 tracing and ordered replay; 015 actual hardware probe; 016 local inference; 017 offline Ask; 018 offline/resource-pressure suite. Respect each spec's dependency edges, not just numeric order.

Start with synthetic hostile-repo fixtures before any consented personal-repo trial. Reconcile the attached goal-contract vocabulary, capture-learning stages and worker configuration. Benchmark the actual machine; simulated hardware output cannot choose a performance gate by itself.

**G1 exit:** A-1 ten-question network-disabled Ask including scoped recall; B-single actual pinned adapter compatibility and evidence-bound merge; hostile hooks/configs denied; axes varied independently; lost external-effect response reconciled; resource pressure preserves task state. Basic budget hard stops, context packs, provenance and retention controls remain included. CLI is sufficient here.

**Review milestone:** the owner can begin bounded daily use after G1 and its consent/safety boundaries pass. This is a personal alpha, not complete R3 MVP acceptance.

## 5. R2 — safe Delegate research (G2)

**Entry:** G1 passes. **Scope/order:** 013 immutable research schema → 019 search/fetch broker → 020 isolated reader → 021 source/citation/quote checks → 022 calibrated support/contradiction/uncertainty → 023 bounded Delegate workflow.

Configure a search backend explicitly and log queries as outbound disclosures. Bind citations to actual fetched snapshots and passage offsets. Separate deterministic source/quotation checks from semantic support judgments. The reader has no privileged actor tools. Keep authentication cookies and private mounts out of the public-web reader.

**G2 exit:** D-1 fixtures reject fabricated sources, wrong quotations and unsupported conclusions; prompt injection cannot invoke privileged actions; private IP/redirect/DNS-rebinding denial; size/time/truncation errors visible; one explicitly authorized live public brief with provenance and uncertainty. Ask/Build still work when Delegate is disabled.

**Review milestone:** the owner now has Ask + Delegate + single-worker Build. Review usefulness and approval burden; carry defects into MVP work rather than expanding SOTA scope.

## 6. R3 — complete MVP functionality and evidence (G3)

**Entry:** G2 passes. **Scope/order:** 024 Codex adapter → 025 bounded plan/DAG → 026 concurrent two-worker admission → 027b final integrated-tree checks/merge approval → 028 React Mission Control → 029 trace/cost/exposure views → 030 complete gates and 14-day trial.

Revision 3 adds MVP-X07–X14: encrypted local owner profile/classification, portable charter/style/model context, explicit connection grants, verified milestones/stalls and bounded repair, quota-aware preferred-provider work plus offline capture, private read-only phone access, measured resource budgets and REA-backed reuse decisions. Their 21 slices are listed after the baseline dependencies in [the R3 build plan](phases/R3-BUILD-PLAN.md). Parent items keep their original phase; these additions deliver by R3 and require new evidence.

Each worker uses an isolated worktree and the same kernel-owned policy/attempt protocol. Passing isolated tests cannot authorize an integrated tree. Mission Control reads the canonical API/event cursor; the UI never becomes another state store. Preserve vendor-neutral contracts and represent unknown quota/cost as unknown.

**Build-complete exit:** A-1, D-1 and B-1 fixtures pass, including two independently configured workers, conflict handling, final-tree verification, stale-epoch rejection and exact merge approval. All 31 MVP AOS items and MVP-X01–X14 are mapped, and all 156 pretrial cases have evidence, including separately scoped live phone/host/provider checks. Freeze the technical candidate, then run the 14-day trial and owner decision recorded by AOS-030-TC04. Final G3 requires all 157 cases; pretrial readiness is not G3 PASS. Mark an immutable MVP candidate with commit, dependency/model/CLI/hardware manifest, setup/backup/rollback instructions and a known-issues list. This is not yet owner-accepted MVP completion.

## 7. Mandatory MVP review checkpoint — stop before SOTA

Owner storage clarification (2026-10-18): MVP-X13 includes opt-in storage-pressure/
growth notifications, honest Docker/backup attribution, anticipated large-write
warnings and owner review options with impact/uncertainty. Agent storage deletion,
pruning and backup-setting remediation are prohibited. The initial
[read-only terminal component](testing/STORAGE_AWARENESS.md) is partial delivery;
admission and unified notifications remain required by R3.

Use [the MVP acceptance checklist](MVP_ACCEPTANCE_CHECKLIST.md) and AOS-030 to review the candidate. Freeze feature additions; perform the full gate suite and a 14-day daily-use trial on explicitly consented scope. A release-blocking fix changes the candidate; re-run affected tests and extend/restart the relevant observation interval so the final accepted candidate has defensible evidence. Document code/version/hardware changes; never mix trial evidence silently.

The owner reviews actual outcomes, source evidence, privacy/egress decisions, approval burden, usability, resource impact, restarts, setup and restore. Existing security/integrity defects block acceptance. Non-blocking issues may be listed with owner, priority and follow-up scope; mandatory gate failures cannot be waived into PASS.

**State distinctions:** NOT_STARTED → BUILDING_MVP → MVP_CANDIDATE → MVP_UNDER_REVIEW → MVP_ACCEPTED. MVP_ACCEPTED means the specified gates and trial passed and the owner accepted that evidence. It does not claim public-production security certification or measured state-of-the-art leadership.

**Two separate decisions:** (1) accept this MVP version; (2) authorize the next SOTA phase. Accepting MVP need not authorize expansion. After acceptance, keep it usable and continue a maintenance-only loop if the owner prefers. Start R4 implementation only when owner acceptance and SOTA authorization are recorded. Planning this roadmap does not grant that future authorization.

## 8. Cross-cutting MVP obligations to keep visible

The frozen master and revised per-item specs have different levels of detail. Carry the following baseline obligations into the named parent plans; do not let them disappear because they are smaller than a standalone AOS item. If not already explicit in a parent plan, attach a scoped acceptance addendum before marking that parent complete.

| Obligation | Parent specs | What must be demonstrated by R3 |
|---|---|---|
| MVP-X01: basic token-broker path | 012,016,029 | Local provider and one explicitly configured API SDK through the same inference contract; opt-in eligible data only, no fallback for Restricted/offline work, mocked CI plus explicitly authorized live compatibility evidence |
| MVP-X02: basic context and capability manifests | 002,008,010,011,024,025 | Minimal task/project packs and static approved tool/model/worker manifests, hashes and compatible harness prompt channels; unsafe repo instructions cannot grant authority |
| MVP-X03: memory privacy lifecycle baseline | 011,017 | Source/validity/supersession, explicit correction, pin/retention metadata and user suppression/delete interface; suppressed facts excluded from new retrieval/context; physical backup/provider deletion limitations disclosed. Automated compaction waits for R6 |
| MVP-X04: hard budget and capacity stops | 006,010,012,024,026,029 | Attempts/process/resource bounds and explicitly configured cash caps, reservation when concurrent spend is possible, no guessing unknown costs/quota and no retry storm or unauthorized switch |
| MVP-X05: local service and operational recovery | 003,005,018,030 | Documented start/restart/reboot behavior, bounded human waits/cancellation, safe artifacts, task-state continuity, backup/restore and runbooks without keeping an LLM reasoning loop alive |
| MVP-X06: small quality baseline | 017,022,027a,027b,030 | A reviewed 10–20-scenario corpus covering Ask/Delegate/Build and failure cases; independent grading plus deterministic checks. Keep development/holdout separation where feasible and preserve versions; no invented hundreds of historical examples |

**Revision-3 additions:**

| Obligation | Parent specs | What must be demonstrated by R3 |
|---|---|---|
| MVP-X07: Encrypted owner profile and canonical classification | 011, 002, 007, 009, 017 | [Normative scope and cases](specification/architecture/05-PERSONAL-PLATFORM-REVISION-3.md#mvp-x07); 3 new R3 slices, 4 added scenarios; IN_PROGRESS / NOT_RUN |
| MVP-X08: Portable assistant charter, communication style and model context | 017, 011, 016, 024 | [Normative scope and cases](specification/architecture/05-PERSONAL-PLATFORM-REVISION-3.md#mvp-x08); 3 new R3 slices, 4 added scenarios; IN_PROGRESS / NOT_RUN; [explicit local-style renderer](design/61-STRUCTURED-LOCAL-STYLE.md) component only |
| MVP-X09: Explicit connection grants and secret boundary | 008, 007, 009, 010, 024, 028 | [Normative scope and cases](specification/architecture/05-PERSONAL-PLATFORM-REVISION-3.md#mvp-x09); 2 new R3 slices, 4 added scenarios; IN_PROGRESS / NOT_RUN; [declaration](design/38-CONNECTION-GRANT-REVIEWS.md) and [root](design/47-CONNECTION-ROOT-SESSIONS.md) components only |
| MVP-X10: Verified milestones, stall detection and bounded repair | 025, 006, 027a, 027b, 029 | [Normative scope and cases](specification/architecture/05-PERSONAL-PLATFORM-REVISION-3.md#mvp-x10); 2 new R3 slices, 4 added scenarios; NOT_STARTED / NOT_RUN |
| MVP-X11: Quota-aware useful work and automatic offline capture | 012, 006, 010, 011, 026, 029 | [Normative scope and cases](specification/architecture/05-PERSONAL-PLATFORM-REVISION-3.md#mvp-x11); 4 new R3 slices, 6 added scenarios; NOT_STARTED / NOT_RUN |
| MVP-X12: Private read-only phone companion | 028, 009, 008, 029 | [Normative scope and cases](specification/architecture/05-PERSONAL-PLATFORM-REVISION-3.md#mvp-x12); 3 new R3 slices, 4 added scenarios; NOT_STARTED / NOT_RUN |
| MVP-X13: Measured lightweight resource and foreground contract | 018, 015, 016, 026, 029 | [Normative scope and cases](specification/architecture/05-PERSONAL-PLATFORM-REVISION-3.md#mvp-x13); 2 new R3 slices, 4 added scenarios; NOT_STARTED / NOT_RUN |
| MVP-X14: Reuse, REA evidence and comparative engineering | 030, 008, 025, 028, 029 | [Normative scope and cases](specification/architecture/05-PERSONAL-PLATFORM-REVISION-3.md#mvp-x14); 2 new R3 slices, 3 added scenarios; NOT_STARTED / NOT_RUN |

Revision 3 preserves the six baseline obligations and adds eight owner-requested obligations. The new cases extend existing AOS case IDs; no new acceptance discriminator or AOS item is invented. G3 has 124 baseline + 33 additional scenarios, and the slice manifest has 93 baseline + 21 additions. These totals describe planning coverage, not executed assertions.

These clarify the baseline MVP and bounded personal-platform additions, not advanced optimizers or autonomous expansion. API/live tests and personal-repo trials are separately scoped when implementing; no credentials are provisioned by this planning task.

## 9. R4 — intelligent routing and compute (G4)

**Entry:** MVP_ACCEPTED and owner authorization to start SOTA. **Scope:** 031 entitlement/consent/uncertainty → 032 controlled engine comparison → 033 adaptive quota/resource/cost governor. Base safety continues from MVP.

The R3 queue already accepts provider/owner observations and authorized bounded best-effort work. R4 improves that baseline; incomplete quota measurement does not prohibit all useful work. Keep precise balances/valuation unavailable when unsupported, and keep no-extra-spend eligibility independently enforced.

Plan children for approved provider telemetry, eligible-backend filtering, task-class success estimates, reset forecasting, hard/soft budget pacing, capacity reservation, scarcity/shadow-price candidates and value-of-information scheduling. Compute scarcity prices only when quota units and remaining capacity are meaningfully observed. Unknown is not unlimited or free.

Benchmark compatible model artifacts across local engines with warm/cold and prefix-reuse conditions, foreground pressure and supported concurrency. Include quantization/offload/batching/cache/affinity and model eviction/slots as measurable options; record unsupported cases. Optional gateway or a different runtime is adopted only with quality/resource/security evidence.

**G4 exit:** cost per verified success, deadline success and foreground impact improve or a documented experiment rules out an unsuitable option; no privacy/consent/budget regression; reservation concurrency, provider 403/429, OOM, thermal/battery and rollback fixtures pass. Research decisions are recorded with raw measurements, not performance promises.

## 10. R5 — richer context, memory and interaction (G5)

**Entry:** G4 and current phase scope reviewed. **Scope:** 034 context/RAG/voice/desktop → 035 scoped computer use. Break each epic into concrete child plans before implementation; do not treat an entire epic as one day of work.

Substreams retain: context provenance and token budgets across harnesses; FTS/embeddings/reranking/conflict handling; local STT/TTS and opt-in voice; tray/hotkey/selected-context capture; notification inbox/quiet hours/focus modes; private phone status/approvals; browser/IDE/office/note-app integrations; multimodal/OCR/image/science/SQL/retrieval specialist manifests; observation/actor separation and human takeover.

An optional MCP front end for Hermes/other clients exposes the same scoped kernel API after it is stable. Keep native harness support; ACP adapters depend on actual compatibility and A2A federation matures in R7. No transport grants extra permission. Rich tool discovery is R6.

**G5 exit:** representative owner-selected repeated tasks show usefulness, retrieval lift and acceptable context/capture cost; cross-project/privacy and prompt-injection fixtures pass; microphone/screen capture is opt-in and visibly controllable; sensitive send/delete/payment/permission actions require exact approval; disconnect/unknown UI/cancel safely stop new actions. Each enabled platform/app has its own conformance evidence.

## 11. R6 — evaluated adaptation, registry and forgetting (G6)

**Entry:** G5; consented labeled outcomes exist. **Scope:** 036 split into evaluation/registry/lifecycle/improvement children.

Retain immutable replay and held-out data; baseline against vendor drift; component, end-to-end and safety evaluation; corrections/candidate mining; prompt/context/routing optimization; semantic+typed tool/model/skill registry; non-privileged periodic scout of approved sources; pinned/signed/permission-reviewed candidates and isolated trials; just-needed descriptor loading; canary/promotion/versioned rollback.

Add hot/warm/cold/tombstoned memory, lineage-aware suppression/purge, pin protection, compaction dry-runs, source-confidence/decay/half-life/value-score research, re-embedding on model changes, storage thresholds and honest backup/provider erasure semantics. Matched comparisons must show memory lift; candidate_helped is attribution, not causal proof.

Specialist capability acquisition remains scoped. The preserved reverse-engineering example is an authorized capability candidate, not automatic installation or a new permission. Local LoRA/QLoRA or offline policy learning is optional after sufficient consented data and superiority over prompting/retrieval are established. Standing rules, privileges, tool installs and high-impact changes require owner review.

**G6 exit:** known-bad changes fail frozen/held-out and security checks; approved promotion has measured utility without gate regression and reproducible revert; a forget request suppresses known derivatives immediately and reports physical erasure limitations; small sample uncertainty and contaminated-label risks remain visible.

## 12. R7 — portable, multi-machine, open-source operation (G7)

**Entry:** G6 and explicitly scoped supported-platform matrix. **Scope:** 037 split into platform, release, upgrade/recovery, remote-executor and operations children.

Retain Linux NVIDIA/CPU-only and Apple Silicon profiles, native Apple inference, optional trust-aware multi-device scheduling and ACP/A2A/extra harness adapters where actually supported. Remote workers cannot inherit owner credentials or data access. Multi-node DBOS/conductor or alternative execution infrastructure is an evidence-driven ADR, not a prerequisite for local MVP.

Deliver pinned/signed releases, SBOM/license provenance, offline install option, no mandatory account/telemetry, platform doctor, setup wizard, versioned API/skill compatibility, tested upgrade/backup/restore, maintainers' security response policy and contribution docs. Verify public naming/package/CLI availability before publishing. Do not claim cross-platform sandbox or signature validity without independent checks.

**G7 exit:** independent fresh install and restore/rollback, cross-platform isolation, offline Restricted egress tests, remote owner-boundary tests, signature verification, external security review and a 14-day supported-platform recovery soak. State supported/experimental/unsupported profiles plainly.

## 13. Full backlog and dependency map

Every active spec is assigned exactly once below. The phase order preserves all actual dependency edges; later phases reuse completed earlier foundations. Read the current spec, common requirements and the relevant dependency docs when planning an item.

| Spec | Phase / track | Deliverable | Dependencies |
|---|---|---|---|
| [AOS-001](specification/specs/AOS-001.md) | R0 / MVP | Repository scaffold, developer toolchain, CI and local services | — |
| [AOS-002](specification/specs/AOS-002.md) | R0 / MVP | Goal contracts, tasks, attempts and database migration v1 | AOS-001 |
| [AOS-003](specification/specs/AOS-003.md) | R0 / MVP | DBOS-backed durable single-task execution and recovery | AOS-002 |
| [AOS-004](specification/specs/AOS-004.md) | R0 / MVP | Synthetic worker, isolated Git workspace and deterministic verification | AOS-003 |
| [AOS-005](specification/specs/AOS-005.md) | R0 / MVP | Minimal goal/approval API and CLI end-to-end synthetic slice | AOS-003, AOS-004 |
| [AOS-006](specification/specs/AOS-006.md) | R1 / MVP | Lease fencing, retry bounds, outbox and external-action reconciliation | AOS-003 |
| [AOS-007](specification/specs/AOS-007.md) | R1 / MVP | Independent project trust, data privacy and autonomy policy model | AOS-002 |
| [AOS-008](specification/specs/AOS-008.md) | R1 / MVP | Sandbox profiles, mount validation and enforceable outbound controls | AOS-004, AOS-007 |
| [AOS-009](specification/specs/AOS-009.md) | R1 / MVP | Loopback API authentication, host/origin hardening and approvals | AOS-005, AOS-007 |
| [AOS-010](specification/specs/AOS-010.md) | R1 / MVP | Hardened Claude Code worker adapter and hostile-repository tests | AOS-004, AOS-008, AOS-009 |
| [AOS-027a](specification/specs/AOS-027a.md) | R1 / MVP | Single-worker verification and protected merge approval | AOS-004, AOS-009, AOS-010 |
| [AOS-011](specification/specs/AOS-011.md) | R1 / MVP | Source-linked personal memory schema and five-stage use events | AOS-002 |
| [AOS-012](specification/specs/AOS-012.md) | R1 / MVP | Routing outcomes, corrections and cloud-exposure event contracts | AOS-002, AOS-007 |
| [AOS-014](specification/specs/AOS-014.md) | R1 / MVP | OpenTelemetry correlation, canonical event replay and SSE | AOS-003, AOS-012 |
| [AOS-015](specification/specs/AOS-015.md) | R1 / MVP | Hardware probe integration and versioned capability manifest | AOS-001 |
| [AOS-016](specification/specs/AOS-016.md) | R1 / MVP | Local inference adapter and warm/cold/pressure benchmarking | AOS-011, AOS-015 |
| [AOS-017](specification/specs/AOS-017.md) | R1 / MVP | Offline Ask and source-scoped memory interaction | AOS-011, AOS-016 |
| [AOS-018](specification/specs/AOS-018.md) | R1 / MVP | Offline, degraded-mode and foreground-resource safety tests | AOS-015, AOS-016, AOS-017 |
| [AOS-013](specification/specs/AOS-013.md) | R2 / MVP | Research source snapshots, hashes, passage spans and claim evidence | AOS-002, AOS-008 |
| [AOS-019](specification/specs/AOS-019.md) | R2 / MVP | Search abstraction and SSRF-safe web retrieval broker | AOS-008, AOS-009, AOS-013 |
| [AOS-020](specification/specs/AOS-020.md) | R2 / MVP | Quarantined web reader and immutable source provenance | AOS-013, AOS-019 |
| [AOS-021](specification/specs/AOS-021.md) | R2 / MVP | Deterministic source citation and exact quotation verifier | AOS-020 |
| [AOS-022](specification/specs/AOS-022.md) | R2 / MVP | Claim-support adjudication, contradiction and uncertainty labeling | AOS-021, AOS-016 |
| [AOS-023](specification/specs/AOS-023.md) | R2 / MVP | Bounded Delegate planner, research brief output and R2 gate | AOS-019, AOS-020, AOS-021, AOS-022 |
| [AOS-024](specification/specs/AOS-024.md) | R3 / MVP | Codex supported CLI adapter and contract suite | AOS-004, AOS-008, AOS-010 |
| [AOS-025](specification/specs/AOS-025.md) | R3 / MVP | Build task DAG and bounded LangGraph reasoning/replan | AOS-003, AOS-016 |
| [AOS-026](specification/specs/AOS-026.md) | R3 / MVP | Concurrent two-worker scheduler, worktree conflict control and admission | AOS-006, AOS-010, AOS-024, AOS-025 |
| [AOS-027b](specification/specs/AOS-027b.md) | R3 / MVP | Integrated multi-worker verification and protected merge | AOS-027a, AOS-026 |
| [AOS-028](specification/specs/AOS-028.md) | R3 / MVP | React Mission Control task views, approvals and event replay | AOS-005, AOS-014, AOS-017, AOS-023, AOS-027b |
| [AOS-029](specification/specs/AOS-029.md) | R3 / MVP | OTel/Phoenix tracing, cost/usage confidence and exposure dashboard | AOS-012, AOS-014, AOS-028 |
| [AOS-030](specification/specs/AOS-030.md) | R3 / MVP | A-1/D-1/B-1 acceptance, chaos and two-week dogfood gate | AOS-017, AOS-018, AOS-019, AOS-020, AOS-021, AOS-022, AOS-023, AOS-024, AOS-025, AOS-026, AOS-027b, AOS-028, AOS-029 |
| [AOS-031](specification/specs/AOS-031.md) | R4 / SOTA | Provider subscription entitlement telemetry and consented quota-aware routing | AOS-012, AOS-026, AOS-029 |
| [AOS-032](specification/specs/AOS-032.md) | R4 / SOTA | Controlled inference engine comparison: Ollama, vLLM and SGLang | AOS-015, AOS-016, AOS-031 |
| [AOS-033](specification/specs/AOS-033.md) | R4 / SOTA | Adaptive quota/resource governor and optional secure API gateway | AOS-026, AOS-031, AOS-032 |
| [AOS-034](specification/specs/AOS-034.md) | R5 / SOTA | Provenance-aware context compiler, hybrid RAG, voice and quick desktop UX | AOS-011, AOS-017, AOS-029 |
| [AOS-035](specification/specs/AOS-035.md) | R5 / SOTA | Sandboxed computer use and authorized desktop/browser integrations | AOS-008, AOS-019, AOS-034 |
| [AOS-036](specification/specs/AOS-036.md) | R6 / SOTA | Offline evaluation, gated improvement, skill registry and memory lifecycle | AOS-012, AOS-013, AOS-021, AOS-022, AOS-034 |
| [AOS-037](specification/specs/AOS-037.md) | R7 / SOTA | Portable open-source release, multi-machine evaluation and sustained operations | AOS-001, AOS-002, AOS-003, AOS-004, AOS-005, AOS-006, AOS-007, AOS-008, AOS-009, AOS-010, AOS-011, AOS-012, AOS-013, AOS-014, AOS-015, AOS-016, AOS-017, AOS-018, AOS-019, AOS-020, AOS-021, AOS-022, AOS-023, AOS-024, AOS-025, AOS-026, AOS-027b, AOS-028, AOS-029, AOS-030, AOS-031, AOS-032, AOS-033, AOS-034, AOS-035, AOS-036 |

## 14. What happens next

R0 is complete for its recorded accepted candidate. Continue R1 using [execution control](phases/R1-EXECUTION-CONTROL.md), current code and the gate manifests: reconcile merged implementation with required evidence, then select a ready unfinished slice or acceptance gap. Pending live provider checks can run separately from independent fixture and implementation work; they still require real evidence before G1 passes. Preserve existing R0 plans and evidence rather than restarting AOS-001-S1. The old [AOS-001 checklist](plans/AOS-001-checklist.md) remains superseded by its [implementation plan](plans/AOS-001-implementation-plan.md).

Build a usable R1 pilot, add R2 verified research, then finish R3 concurrency/dashboard and the release trial. Freeze and review the MVP at the explicit checkpoint. SOTA epics remain visible and measurable, with detailed child plans generated after MVP feedback rather than before hardware, workload and integration facts exist.

The old architecture's Phase 0–5 labels and this roadmap's R0–R7 labels use different granularity. Always reference the R release and AOS ID in implementation issues to avoid phase-name ambiguity. The full target is preserved; optional framework choices require evidence instead of installing every named alternative together.

## 15. Personal-platform continuity across MVP and SOTA

R3 delivers the bounded owner profile/style, useful-work quota queue and private read-only phone view. R4 expands telemetry/forecasting, model qualification and Linux efficiency. R5 adds a versioned qualified Byzantium voice adapter, separate TTS, richer style/context, push/approved remote actions and per-app integrations. R6 adds consented coaching/graph experiments, permitted teacher datasets and post-training only after measured benefit over prompting/retrieval/skills, with independent promotion/rollback. R7 adds adversarial multi-user/multi-host boundaries and distribution. No brain metaphor, graph database, fine-tune or release name establishes intelligence or SOTA leadership.

Use REA's investigation workflow for material borrowing/recreation: direct source inspection when source is complete, artifact/runtime tools when that evidence is needed, pinned findings and minimum tested integration. Pythonic code does not require rewriting useful browser/native components. Keep account quotas separate from API money, ordinary offline knowledge from training eligibility, and inference/learning candidates separate from accepted decisions. The revision-3 spec supplies exact boundaries and the coverage register preserves the original full target.

## 16. The interface, in the owner's words

The owner's message of 2026-12-25, unchanged:

> The interface screams AI slip. The design, color, UX, interactivity. I want it to be as minimal as possible, use Apple aesthetics and design principles and redesign to make the user work with it easily, efficiently and quickly! It must be seamless. We are not just asking for permissions through panestria. We are learnjng user behavior, user needs and much more! We want not only orchestration but leading but increasingly seamless working to be able to achieve more with the agent OS in creating and driving software factories, performing reflecting, having multiple persistent agent and collaborate with the local LLM models and learn how the user is working quickly and accurately, deploying swarms when actually needed and not just running them without any real value , properly utilizing the subscription amounts and using the limits properly, using the right priorities for the user and having what the recommended options should be based on the works. Making this ultra personalized so that it works extremely efficiently and breaks the speed records because with any other software competitors given the optimizations we can do to the system. So I need you to do all these. Please research, plan and review with design experts and the latests advancements to share the designs and ratings with proper rubric and why so that I can choose the right one !

On 2026-12-26 the owner chose the design: one list of work in plain words, laptop first, with one view of all agents and projects. The phone shows the same list and changes nothing until step 5 of ADR 0017.

Each part is done only when its test passes. The answers of every test are written down before the test runs. The numbers are proposals until the owner changes or confirms them. On 2026-12-26 none of these parts is finished, and none of these tests has run.

| Part | What it means | The test |
|---|---|---|
| **Leading** | The page says what to do next, and a lead agent splits a goal and watches the others. It brings the owner decisions, not questions that it could answer itself | Before the test the owner writes down the right next step for 20 situations, and for 5 goals the questions that only they can answer. The first proposal matches in at least 16. Nothing starts before the owner's click. Each goal brings at most two questions, all from that list. One agent is made to hang, and the page says so within 5 minutes |
| **Learning how I work** | It notices what the owner prefers, says so in plain words, and uses it | 100 decisions in order. From the first 50 it predicts the last 50, and at least 5 more of these 50 are right than with "the same as last time". Everything learned is on one page and can be switched off. After that, its proposals equal those of a new installation. After 10 decisions in a confidential project, what is stored is unchanged |
| **Local models** | The model on this computer does small jobs, so that they cost nothing of a plan | 50 pairs of titles and summaries, shown without names: the agent's text is preferred in at most 30. Making them uses no turn of a plan, and works with the internet off. For four described computers (too small, normal, with a graphics card, a Mac) it picks the model that was written down before. It offers the graphics card once, and after a no it stays off. On the computer that is too small, the page works without a model |
| **Swarms only when they win** | Several agents work at once only where that was measured to be better | 10 goals, 5 with parts that depend on each other and 5 with independent parts. Each is done three times with one agent and three times with several. Better means that more of the checks written before are passed, or as many in at most 70% of the time. For the first 5 it proposes one agent. For the others it proposes several exactly where they won, and the page shows what more it costs |
| **Plan limits** | It uses what the owner has paid for, and never more | With made-up vendors that report limits: the page shows exactly what the vendor says, and "not known" stays "not known". Work stops before the owner's reserve is touched, also when six threads ask at the same moment. After a reset, only work goes on that the owner had already allowed. The made-up vendor offers paid extra use, and no request for it is sent |
| **Suggestions** | One recommended option, with the reason | Every suggestion has one reason that the owner can check with one click. Taking it is one step. It can be undone, or the page says before the click that it cannot. A refused one comes back only if its written reason is a different one. In the 20 situations the owner takes at least 14 |

The rest of the message has tests of its own:

| Part | The test |
|---|---|
| **Minimal, easy and quick** | Five people who have never seen the page each answer at least 9 of 10 written questions about it, on the laptop and on the phone. The seven usual jobs take at most 13 steps together, where a step is one click or one text that is sent: look at finished work and accept it, start new work, allow a command, tell an agent something, change how many agents work, correct what was learned, take the last step back. The page reacts visibly within 0.1 seconds |
| **Agents that stay, and look back** | After a restart of the computer and the owner's "continue", a thread answers 5 of 5 questions about what was said before. After a goal, the lead names at most three things to do differently. Each is used only after the owner's yes. One number for it is written down before, and compared after the next 5 goals |
| **All agents and projects in one view** | With agents at work in three projects, one page on the laptop shows every agent, every project and what needs the owner |
| **The phone only shows** | On the phone, nothing can be started, answered or changed until step 5. The server refuses it too |

Since 2026-12-31 a page test holds a part of "Minimal, easy and quick", with made-up work: four of the seven usual jobs (look at finished work and accept it, start new work, allow a command, tell an agent something) take 8 steps together. Each job begins at the list of all work, and the way back to it (Esc) is not counted. Accepting means that the changes are on a new branch of the project. Each step changes the words on the page within 0.1 seconds, also when the server is slow. The other three jobs are not built yet, and no newcomer has tried the page.

Tests with AI readers are only a first check. The tests about understanding and suggestions count when real people have done them. These tests are not in the test catalog yet and belong to no gate.
