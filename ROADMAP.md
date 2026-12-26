# clangd-resolverator roadmap

**Status — DB10 storage cutover qualified for JKX.** The symbol
server can import a partitioned register, serve it from memory and checkpoint
incremental edits. Context indexing, job recovery and comparison are available
for evaluation. Keep the gates below independent of the storage migration.
The [first public register](https://github.com/mrnuku/jkx-sourcemap-db/tree/cdc5e12b520e8837d4a6f43cab8f77b6964d6cd3)
matched its legacy projection across 1,383 responsibilities, 3,305 block
mappings, 6,597 placement records and 12 sampled reverse lookups. JKX
reproduced the dashboard and ownership report using identical analysis
inputs. Both checkout paths resolved 647 historical revisions. A clean
checkpoint wrote zero files. JKX switched its default client at `a9cb70b58`
and retained the prior register for rollback. Historical compiler coverage,
current-source review and full incremental scan equivalence remain separate.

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
| DB1 | Define the schema 6 symbol server API and its in-memory SQLite workspace. | Exercise atomic batch edits, validation, stale revision rejection and recovery of acknowledged edits after a forced stop. |
| DB2 | Stream existing schema 5 partitions and fragments through a lossless importer. | Round-trip every ID, ordering, review, prior descriptor, participant set and evidence link. Measure memory and deduplication. |
| DB3 | Implement server-side compaction and deterministic, partitioned SQL checkpoints for Git. | Compare logical content before and after compaction, interrupt publication, rebuild from a clean checkout and verify byte-stable exports and partition locality. |
| DB4 | Ingest the validated DB0 profiles for reference and target builds. | Reproduce the DB0d coverage report from stored contexts. Detect stale inputs and reject ambiguous profile selection. |
| DB5 | Serve indexed symbols and their sourcemap relationships through the same workspace API. | Resolve definitions, callers, fields, overrides, header and inline blocks without live clangd. Return provenance and freshness for each context and require live verification for refactors. |
| DB6 | Invalidate affected facts and dependent comparisons incrementally. | Compare incremental results with a clean scan after body, header, macro, dispatch, dependency and compiler changes. Preserve unaffected reviews. |
| DB7 | Add durable jobs, profiling, progress and memory-aware scheduling. | Interrupt and resume a scan, retry a failed worker and compare serial and parallel outputs. Record wall time and peak memory. |
| DB8 | Rank candidate matches using structural and semantic evidence. | Evaluate renamed, split, merged and deliberately ambiguous examples against reviewed pairs. Explain each score. |
| DB9 | Compare mapped decisions across projects and revisions. | Distinguish shared logic, parameter changes, missing branches, differing callees and upstream corrections. Retain uncertainty. |
| DB10 | Qualify downstream reports and migration. | Reproduce the baseline dashboard, ownership counts and reverse lookups. Explain any differences and verify rollback before switching defaults. |

### DB0 reference compilation databases

After defining context identity, run these checks with JKX as the first
consumer. Keep target selection and legacy project readers in JKX tooling.
Resolverator owns generic database discovery, context selection and diagnostics.
Keep generated databases and build products local to each checkout.

| Stage | Work | Acceptance check |
|---|---|---|
| DB0a | Generate OpenJK compilation databases with `configure-cmake`, Ninja and `CMAKE_EXPORT_COMPILE_COMMANDS=ON`. Enable Outcast SP explicitly alongside Academy SP and Academy MP game, cgame and UI. | Match the configured target lists to emitted commands. Retain every distinct command for shared files and identify each target's generated headers. |
| DB0b | Reconstruct Outcast MP commands from the pinned Raven Visual Studio projects for game, cgame, UI and botlib. | Compare source membership, exclusions, per-file options, includes and defines with each selected configuration. Check `bg_pmove.c` with and without `QAGAME`. Record every unsupported or translated legacy flag. |
| DB0c | Inventory original Raven release build definitions independently of OpenJK. Reuse DB0b where the pinned release matches. | For each original target, record revision, local changes, platform, architecture, toolchain and build evidence. Identify unavailable dependencies and unverified branches explicitly. Never substitute OpenJK flags for missing release evidence. |
| DB0d | Exercise explicit profile selection against the reference databases and JKX's existing Meson database. | Resolve the same file under server and client profiles in both query orders. Check active branches, callers, an included header and fresh diagnostics. Reject ambiguous lookups and verify that cached results never cross profiles. |

Before relying on semantic comparisons, publish per-target counts of expected
units, generated or reconstructed commands, confirmed contexts, missing or
ambiguous selections, inferred contexts, unsupported cases and diagnostic
failures or timeouts. Count distinct contexts separately from unique files.
Retain incomplete targets for source review without granting semantic credit.

## Symbol server and editing API

The integrated resolverator symbol server owns one in-memory SQLite working
database per active workspace. It serves symbol queries, sourcemap edits and
compaction from that database. The CLI, Python SDK, JKX adapter and agents
use the same versioned API. Keep database handles private to the server.
Generated SQL partitions are interchange files. Never edit them directly.

- **Startup.** On every workspace start, read the complete checked-out sourcemap
  repository into in-memory SQLite. Verify the manifest and every partition,
  including all variants, symbols stored in Git, mappings, evidence and review
  history. Stream the import to bound temporary memory. A local cache never
  replaces this read. Reject missing, corrupt, unlisted or duplicate partitions
  and detect checkout changes during import.
- **Readiness.** Verify the imported snapshot, replay durable edits against
  the matching base and check integrity and foreign keys before serving any
  data. Expose startup progress and errors through status. If the full register
  cannot fit, report the failure without serving partial data. Return a revision
  token with each snapshot. Only derived indexes outside Git may load on demand.
- **Edit.** Accept typed batches with a request ID and expected revision.
  Validate references, record review history and invalidate affected facts in
  one transaction. Serialize writers. Persist the replayable batch and its
  resulting revision before publishing or acknowledging it. Roll back failed
  writes and make retries idempotent. Only indexers replace compiler-derived
  facts. Reviewers edit mappings, annotations and decisions.
- **Compact.** Offer a preview and an explicit operation against a pinned
  revision. Deduplicate identical payloads, reclaim unreachable cache entries
  and repack SQLite pages. Preserve stable IDs, ordering, evidence, historical
  references and pending edits. Verify logical equality, foreign keys and
  integrity before switching generations. Reject a stale switch. Bound peak
  memory and leave the active generation intact on failure or cancellation.
  Report reclaimed bytes and rows by category. Compaction never implies review.
- **Checkpoint.** Export a consistent revision through the API. Publish only
  after a verified round trip. Retain the previous recoverable checkpoint and
  retire only journal entries covered by a durable replacement. Verify recovery
  after interruption at each publication boundary, including concurrent edits.

## Data ownership

Adapt the original Resolverator's separation of reviewed facts, derived analysis
and workflow journals. Keep Python 3.11+ standard-library storage and preserve
existing CLI and HTTP contracts or provide an explicit versioned migration.

| Local database | Contents | Recovery |
|---|---|---|
| Server SQLite `:memory:` | Active register, reviews, evidence and resident symbol partitions | Restore the register from a verified checkpoint plus the durable edit journal. Rehydrate indexed facts from the analysis cache. |
| Local edit journal | Ordered accepted batches, request IDs, revisions and checkpoint identity | Replay exactly once against the matching base. Report a base mismatch before serving edits. |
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

Test full startup with cold and warm caches, a missing partition, a corrupt
partition and a mismatched journal. Compare all imported records with the
checkpoint before replay. Measure time to readiness and peak memory.
Benchmark cold, warm, one-file, shared-header and interrupted scans.
Report storage, memory, elapsed time, cache reuse and unresolved mappings
separately. After DB10, hand the verified placement report back to JKX
for its L0–L7 migration. Gameplay changes remain in the downstream project.
