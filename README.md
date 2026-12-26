# clangd-resolverator

`clangd-resolverator` is a persistent, agent-oriented C and C++ source-analysis
service. It runs one warm clangd process per workspace, exposes normalized JSON
through the `clangd-rslvr` CLI and an authenticated localhost API, and previews
clangd refactors as recoverable transactions before any source is changed.

The service uses clangd's compilation database and protocol contracts rather
than parsing C++ itself. See clangd's documentation for
[compile commands](https://clangd.llvm.org/design/compile-commands) and
[protocol extensions](https://clangd.llvm.org/extensions).

## Install

Python 3.11 or newer and a usable clangd are required. CMake, Meson and Ninja are only needed when the target project uses them to
generate its compilation database.

```powershell
python -m pip install -e D:\things\analysis\clangd-resolverator
clangd-rslvr --help
```

Clangd lookup order is `--clangd`, `CLANGD_PATH`, `PATH`, then the latest Visual
Studio LLVM installation found through `vswhere` on Windows.

## Workspace lifecycle

All commands accept `--root` and optional `--instance` before the command name.
Services never auto-start.

```powershell
clangd-rslvr --root E:\src\project configure-cmake --build build\clangd
clangd-rslvr --root E:\src\project doctor --database build\clangd
clangd-rslvr --root E:\src\project start --database build\clangd
clangd-rslvr --root E:\src\project status
clangd-rslvr --root E:\src\project capabilities
clangd-rslvr --root E:\src\project restart
clangd-rslvr --root E:\src\project stop
```

`--database` accepts either `compile_commands.json` or its directory. If it is
omitted, the client first honors an unconditional
`CompileFlags.CompilationDatabase` in the workspace `.clangd`, then checks the
root, `build/` and Meson-style `builddir/` conventions, and otherwise lets clangd perform its normal
discovery. Use repeatable `--clangd-arg` options for server flags that are
genuinely required by a workspace.

### Meson projects

Meson's Ninja backend already writes `compile_commands.json`. Run the target's
normal Meson setup/reconfigure and build workflow first, then point the service
at that directory. Do not use `configure-cmake` for a Meson project. Projects
with a specialized build wrapper should keep using it; the service consumes the
resulting database without rewriting compiler commands or selecting build flags.

```powershell
clangd-rslvr --root E:\src\project doctor --database builddir
clangd-rslvr --root E:\src\project start --database builddir
```

An explicit database or workspace `.clangd` setting takes precedence over
conventional-directory discovery. `doctor` reports missing source paths to help
detect databases left over from a branch switch; missing generated inputs can
also mean that the build has not finished yet. Quoted compiler paths in command
strings and compiler paths relative to each command's directory are supported.

On Windows the service and clangd child are launched with `CREATE_NO_WINDOW`.
They do not open console windows. Service logs and state are stored beneath
`%LOCALAPPDATA%\clangd-resolverator`; Linux uses `$XDG_STATE_HOME` or
`~/.local/state`, and macOS uses `~/Library/Application Support`. Instance IDs
include a hash of the canonical root, so identically named instances in
different projects do not collide.

## Semantic analysis

Positions supplied to the CLI are one-based. Clangd's negotiated UTF encoding
is handled by the client.

```powershell
clangd-rslvr --root E:\src\project definition src/main.cpp 20 15
clangd-rslvr --root E:\src\project declaration src/main.cpp 20 15
clangd-rslvr --root E:\src\project type-definition src/main.cpp 20 15
clangd-rslvr --root E:\src\project implementation src/main.cpp 20 15
clangd-rslvr --root E:\src\project references src/main.cpp 20 15
clangd-rslvr --root E:\src\project hover src/main.cpp 20 15
clangd-rslvr --root E:\src\project symbol-info src/main.cpp 20 15
clangd-rslvr --root E:\src\project calls src/main.cpp 20 15 --direction both --depth 2
clangd-rslvr --root E:\src\project types src/widget.hpp 8 7 --direction both
clangd-rslvr --root E:\src\project symbols src/main.cpp
clangd-rslvr --root E:\src\project workspace-symbols WidgetController
```

Source-understanding commands include `diagnostics`, `ast`, `inlay-hints`,
`semantic-tokens`, `highlights`, `folding-ranges`, `selection-range`,
`completion`, `signature-help`, `switch-source-header`, and `memory`. Range
commands accept start line/column followed by end line/column. Unsupported
capabilities return structured errors; they are not emulated heuristically.

`raw METHOD --params JSON` is available for forward-compatible, read-only LSP
experiments. It rejects `workspace/applyEdit` and `workspace/executeCommand`.

Diagnostics requests force a versioned reparse, including for an unchanged source
whose included headers or build flags changed. Results wait for that document
version; a timeout is an error, never an invented empty/clean diagnostic list.
Run diagnostics before relying on navigation after external header edits. This
keeps one warm clangd process; no source mutation or service restart is required.

## Refactor transactions

Rename and formatting return a preview transaction without modifying source:

```powershell
clangd-rslvr --root E:\src\project rename src/main.cpp 20 15 BetterName
clangd-rslvr --root E:\src\project format src/main.cpp
clangd-rslvr --root E:\src\project code-actions src/main.cpp 20 1 20 30
```

Pass `--apply` to rename or format only when immediate mutation is intended, or
inspect and apply the returned transaction separately:

```powershell
clangd-rslvr --root E:\src\project transaction show <transaction-id>
clangd-rslvr --root E:\src\project transaction apply <transaction-id>
clangd-rslvr --root E:\src\project transaction undo <transaction-id>
clangd-rslvr --root E:\src\project transaction prune --older-than-days 30
```

Transactions support ordered text edits plus LSP create, rename, and delete
resource operations. Apply verifies existence and SHA-256 hashes, confines all
paths to the workspace, rejects symlink escapes, saves complete backups, and
rolls back on failure. Undo also verifies that applied content has not changed.
Backups are retained until explicit pruning.

## Local JSON API

`api-info` prints the loopback base URL and bearer token for the selected
instance. The token is sensitive local state.

```powershell
$api = clangd-rslvr --root E:\src\project api-info | ConvertFrom-Json
$headers = @{ Authorization = $api.authorization }
Invoke-RestMethod -Headers $headers -Uri "$($api.baseUrl)/v1/status"
Invoke-RestMethod -Method Post -Headers $headers `
  -ContentType application/json -Uri "$($api.baseUrl)/v1/query" `
  -Body '{"operation":"workspace-symbols","query":"Widget"}'
```

Supported version-1 surfaces are `GET /v1/status`, `GET /v1/capabilities`,
`POST /v1/query`, transaction show/apply/undo/prune, and authenticated shutdown.
Responses contain `schema`, workspace and instance identity, clangd version,
position encoding, operation, and either `result` or a structured `error`.

## CMake integration

Clangd needs the exact compiler, include, define, target, and language flags for
each translation unit. The reusable setup command locates CMake and Ninja,
imports the latest Visual Studio x64 developer environment on Windows, configures
the build, and verifies the generated database:

```powershell
clangd-rslvr --root . configure-cmake --build build/clangd
clangd-rslvr --root . doctor --database build/clangd
clangd-rslvr --root . start --database build/clangd
```

The default is a Debug Ninja build. Override discovery with `--cmake` or
`--ninja`, select another single-configuration generator with `--generator`,
and pass project-specific cache values through repeatable `--cmake-arg`:

```powershell
clangd-rslvr --root . configure-cmake --build build/clangd `
  --cmake-arg=-DBUILD_TESTING=ON
```

Existing configure presets are supported when their output directory is stated
for database verification:

```powershell
clangd-rslvr --root . configure-cmake `
  --preset windows-clangd --build build/windows-clangd
```

Internally this always enables `CMAKE_EXPORT_COMPILE_COMMANDS`. The equivalent
manual CMake command is:

```powershell
cmake -S . -B build/clangd -G Ninja `
  -DCMAKE_BUILD_TYPE=Debug -DCMAKE_EXPORT_COMPILE_COMMANDS=ON
```

Visual Studio generators do not emit `compile_commands.json`, so use a Makefile
or Ninja navigation configuration. `configure-cmake` handles `VsDevCmd.bat` and
Visual Studio's bundled tools without opening console windows. This navigation
configuration does not replace ordinary Visual Studio Debug/Release presets.

An optional project `.clangd` can select the database and tune indexing:

```yaml
CompileFlags:
  CompilationDatabase: build/clangd
Index:
  Background: Build
```

Regenerate the database after changing targets, generated sources, compile
definitions, include paths, toolchains, or configuration. Use distinct service
instances when one source tree needs several incompatible compilation databases.

## Development

```powershell
python -m unittest discover -s tests -v
```

The tests cover encoding, database inspection, authenticated HTTP, and
journaled WorkspaceEdit apply/rollback/undo. Real-clangd smoke validation should
also be run when protocol behavior changes.

## Semantic blocks

Use `block-list file [line] [--through lastLine]` to enumerate functions, branches,
loops and contained statement ranges. `block-at file line column` and
`block-dependencies file line column` return enclosing descriptors with ordered
references. Coordinates are one-based with exclusive ends. Pass a saved descriptor
JSON object to `block-resolve descriptor.json [files...]` or `block-diff` for the
same resolution plus changed fields. Supply candidate files explicitly after moves.
`block-batch requests.json` accepts a JSON array of these query objects (HTTP
operation block-batch, items array) in input order.

For header provenance, the resolver follows quoted includes relative to each
includer through workspace headers and fragments. Editing or removing an
intermediate file invalidates its cached chain. This is a source reachability
check. It does not evaluate preprocessor conditions or infer include paths.

For an unresolved line in a `.inl` or `.inc` file, the resolver checks for one
direct quoted include in a compiled workspace source. Clangd must confirm the
include target. A temporary in-memory expansion at that site preserves the
parent's declarations and compile flags. Block locations refer to the fragment.
Whole-file queries also include context-only definitions. Ambiguous, indirect
or unconfirmed includes retain standalone results. This applies to block queries
only. Diagnostics on an isolated fragment still reflect its standalone parse.

A JSON `block-list` request may specify `anchors` to limit dependency analysis
in very large functions. Each entry supplies a block `kind`, one-based `line`
and optional token `fingerprint`. The query returns selections of that kind at
the original line or with the same fingerprint anywhere in the function,
including duplicate matches. Omit anchors for an unrestricted search.

Location and adjacent tokens assist matching. Identical bodies in another function
are extraction candidates only. Ambiguity, unresolved symbols, indirect includes
without a verified build context and unavailable queries require inspection.
Empty reference USRs indicate local or unresolved identities. Macro expansions
and inactive branches need separate source review. No command updates source.

## Source maps

### Schema 6 workspace

Start with `clangd-rslvr --instance review start --sourcemap PATH` from
the analysis project. Supply the project's compilation database and clangd
as usual. PATH points to a checkout containing `schema6.json`. Check readiness
with `clangd-rslvr --instance review sourcemap '{"operation":"status"}'`.
Only status is available while the server validates and loads every partition.

Use `clangd_rslvr.sourcemap.client.Client` or POST to the authenticated
`/v1/sourcemap` endpoint. Read the current revision, pass it as `expected`
on dependent requests and give each edit a unique request ID and reason.
Retry an interrupted request with its original ID and body. A successful edit
is journaled locally. Only an explicit `checkpoint` exports it to Git files.
Review the changed manifest and SQL tail together. Never edit generated SQL.

Check for `metadataHistory: true` in the status result before reading or
editing a workspace with header revisions. Older services see only the
original header. Use `edit-metadata` with `key`, `value`, `expected`, `requestId` and `reason`
to replace an existing list in the register header. Services advertising
`metadataDictionary: true` also accept a dictionary with the same keys as
the original field. Use this to update references without dropping entries.
The Python SDK provides
`Client.edit_metadata` for the same operation. Fetch the current header with
`metadata`, or supply `atRevision` to recover an earlier header. The response
revision always identifies the live workspace. Prior values survive compaction.

Use `compact-preview` to estimate costs before requesting `compact` with
an explicit revision and sufficient memory budget in bytes. Checkpoint the
compacted workspace separately to isolate partition rewrites from reviews.
Keep one writer per checkout. Checkpoint before switching revisions or
moving the checkout. Use a separate clean checkout for comparisons.

See the [source map roadmap](ROADMAP.md) for planned SQLite storage,
multi-project analysis and semantic comparison.

The `clangd_rslvr.sourcemap` Python package connects stable decision IDs to
C/C++ source blocks. Projects supply their own variant sets, symbol indexes,
dispatch names and review policy. The package requires Python 3.11+ and uses
the existing block query protocol.

- `store.load(path, project=...)` reads a standalone register or an ordered
  index. A projection can discard review history as each row is read.
  Only write full registers with `store.write(path, register)`. Use a
  dedicated directory and the same optional `split` area names for both.
- `reconcile.inspect_targets(endpoints, index, query)` takes ordered
  (ID, target) pairs, a symbol index of (file, line, metadata) tuples and a
  callback that submits a list of block queries and returns results in order.
  Targets carry a symbol and a block descriptor. Optional `additional_workers`
  are callbacks for independent warm services on the same workspace and
  compilation database. File groups stay together, including retries.
  No service is launched automatically. Each instance costs memory.
- `reconcile.reverse`, `impacts` and `sharing_impacts` distinguish caller
  propagation from direct changes to reachability. `sharing.inventory`
  groups resolved descriptors while retaining each mapping's own evidence.
  See `tests/test_sourcemap.py` for the tuple formats and an example.

Inspect an existing JSON array of sharing inventory rows offline with

```text
python -m clangd_rslvr.sourcemap.ownership --root src/app --scopes common desktop mobile --output analysis
```

This reads `analysis/sharing.json` and writes `ownership-snapshot.json` and
`ownership-snapshot.md`. The output identifies its input by SHA-256. A file
with a different observed participant set needs caller review before a move.
The report leaves the register untouched.
