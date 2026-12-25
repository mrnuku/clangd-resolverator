# clangd-resolverator roadmap

**Status — proposed, paused before DB0.** Start by defining compilation
context identity and testing it on one source file built for two targets.
The [current source map package](README.md#source-maps) already supports
partitioned JSON, block reconciliation, sharing groups, ownership reports
and optional workers backed by separate warm services.

## Goal

Compare C and C++ projects with semantic evidence on both sides of a port,
fork or refactor. Preserve the difference between original releases, upstream
corrections and local adaptations. Let reviewers follow a decision from
several reference blocks to one or more implementation blocks and back.
Keep project-specific variants, scoring and scheduling in the consuming project.

## Delivery order

| Stage | Work | Acceptance check |
|---|---|---|
| DB0 | Define project, revision, build profile and translation unit identities. | One file compiled under two macro sets retains both active branches independently. |
| DB1 | Design relational storage for decisions, evidence and review history. | Query current reviews without loading their history. Check foreign keys and integrity. |
| DB2 | Stream existing schema 5 partitions and fragments through a lossless importer. | Round-trip every ID, ordering, review, prior descriptor, participant set and evidence link. Measure memory and deduplication. |
| DB3 | Export deterministic, partitioned SQL checkpoints for Git. | Rebuild from a clean checkout, repeat the export byte-for-byte and verify a single edit changes only affected partitions. |
| DB4 | Acquire and validate compilation databases for reference and target builds. | Report missing, ambiguous, inferred and unsupported contexts separately. Confirm representative flags and branches against the real build. |
| DB5 | Persist semantic indexes per project and build context. | Resolve definitions, callers, fields, overrides, header and inline blocks on both sides with source provenance. |
| DB6 | Invalidate affected facts and dependent comparisons incrementally. | Compare incremental results with a clean scan after body, header, macro, dispatch, dependency and compiler changes. Preserve unaffected reviews. |
| DB7 | Add durable jobs, profiling, progress and memory-aware scheduling. | Interrupt and resume a scan, retry a failed worker and compare serial and parallel outputs. Record wall time and peak memory. |
| DB8 | Rank candidate matches using structural and semantic evidence. | Evaluate renamed, split, merged and deliberately ambiguous examples against reviewed pairs. Explain each score. |
| DB9 | Compare mapped decisions across projects and revisions. | Distinguish shared logic, parameter changes, missing branches, differing callees and upstream corrections. Retain uncertainty. |
| DB10 | Qualify downstream reports and migration. | Reproduce the baseline dashboard, ownership counts and reverse lookups. Explain any differences and verify rollback before switching defaults. |

## Data ownership

Adapt the original Resolverator's separation of reviewed facts, derived analysis
and workflow journals. Keep Python 3.11+ standard-library storage and preserve
existing CLI and HTTP contracts or provide an explicit versioned migration.

| Local database | Contents | Recovery |
|---|---|---|
| `sourcemap.sqlite` | Authoritative working register of projects, variants, responsibilities, outcomes, block mappings, reviews and evidence | Rebuild committed state from versioned SQL checkpoints. Preserve pending edits separately until checkpointed. |
| `analysis.sqlite` | Reproducible symbols, types, include and call edges, descriptors and comparison candidates | Recompute affected facts from pinned inputs. |
| `workflows.sqlite` | Durable jobs, task leases, attempts, errors, events and timing | Resume completed units idempotently and reclaim expired work. |

Index hot queries by project, context, symbol, file, block and caller/callee.
Separate current rows from append-only reviews. Store immutable payloads
once by content hash, preserving their order and references. Use bounded
transactions, a single writer per store and read-only clients where possible.
Keep databases, WAL files, caches and service state out of Git. Validate
checkpoint recovery before retiring the JSON reader.

## Semantic comparison

- Identify each compilation context by repository, pinned revision and local
  changes, build target, working directory, compiler, effective arguments
  and translation unit. Retain the including unit for headers and fragments.
  Keep runtime variants independent of compilation contexts.
- Prefer build-generated `compile_commands.json` files. Preserve duplicate
  source paths with different commands. Isolate incompatible contexts using
  explicit profiles. Keep syntax-only discovery available for inactive
  branches and unbuildable references, with its limitations visible.
- Use clangd USRs within their project and context. Connect projects through
  reviewed many-to-many block mappings. Preserve stable IDs across moves.
  Compare guards, types, state changes, call order and dependencies. Keep
  reachability review separate from behavioral impact on callers.
- Key cached facts by source and transitive include contents, command,
  toolchain, inline context and analysis version. Reject stale results if
  inputs change during a scan. Keep previous evidence when reopening reviews.

### Initial recognition experiment

Try decision structure and control flow (25%), reviewed callees (20%),
referenced state and fields (15%), constants and enums (10%), parameter
and return types (10%), reviewed callers (10%), names (5%) and ownership
context (5%). Calibrate against held-out examples. Prevent circular
reinforcement by propagating from reviewed matches only. Leave ties and
weak matches unresolved. A score grants no equivalence or implementation credit.

### Scan execution

Profile symbol, AST, dependency and overlay requests before increasing
concurrency. Reuse work within an immutable document snapshot. Preserve
per-service serialization during temporary inline overlays. Distribute file
groups across explicitly started, compatible workers within a memory budget.
Expose completed, cached, queued, retried and failed units, active file,
elapsed time and an ETA when throughput supports one. Keep the durable task
journal separate from the bounded diagnostic timing buffer.

## First downstream qualification

Use JKX as an external consumer. Compare pinned Raven releases, maintained
OpenJK and the unified JKX game module. Start with Academy multiplayer
`bg_pmove.c` compiled under `_GAME` and `_CGAME`. Verify that a server-only
event stays absent from client prediction. Include a shared header, an
inline fragment and a runtime title override. Validate legacy project
settings against their build definitions before trusting reconstructed
commands. Keep JKX's four runtime variants and nine ownership scopes in
its adapter.

Benchmark cold, warm, one-file, shared-header and interrupted scans.
Report storage, memory, elapsed time, cache reuse and unresolved mappings
separately. After DB10, hand the verified placement report back to JKX
for its L0–L7 migration. Gameplay changes remain in the downstream project.
