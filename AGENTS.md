# Agent guidance

clangd-resolverator is the reusable semantic navigation and source-analysis
client for C and C++ projects. It owns no target source and treats clangd plus
the selected compilation database as analysis authorities.

## Analysis workflow

- Run `clangd-rslvr --root <project> doctor` before the first analysis pass.
- For a CMake project without a database, use `configure-cmake`; do not duplicate
  Visual Studio environment, CMake, or Ninja discovery in the target repository.
- For Meson projects use the target's Meson setup/reconfigure or specialized build wrapper; consume its Ninja compile_commands.json directly (conventional builddir/ is discovered). Do not route Meson through configure-cmake or rewrite its compiler flags in this service.
- Start the named workspace service explicitly and keep it alive for the whole
  analysis campaign. Do not start surprise services from a query.
- Use clangd for declarations, definitions, types, references, calls,
  inheritance, diagnostics, ASTs, and refactor previews. Use `rg` for literal
  text and file discovery.
- Treat `compile_commands.json` as parsing authority. If it is missing or stale,
  regenerate it with `configure-cmake` or the target project's specialized build
  workflow; never guess a project's compiler flags in this repository.
- Use one-based line and column values at the CLI. Results are normalized to
  workspace-relative paths where possible.
- Diagnostics are version-gated fresh parses. Run diagnostics after external header/build changes before relying on dependent navigation; a timeout is not a clean check.
- Inspect `status` when a result appears incomplete. Report unsupported server
  capabilities, indexing progress, and diagnostics rather than inventing an
  answer.

## Long-lived services and new files

- A workspace service may remain running indefinitely. Use a separate service,
  compilation database, and state identity for each worktree; never point one
  worktree at another worktree's database.
- Ordinary source and header edits require neither database regeneration nor a
  service restart. Keep the warm service and index alive during the campaign.
- An included header becomes analyzable through its indexed translation unit.
  A standalone header may use clangd's inferred nearby compile command; treat
  results as provisional until a compiled target reaches it.
- A new C or C++ translation unit may also receive an inferred command, but it
  is not authoritative or guaranteed to join the background index. After the
  file is added to the build, regenerate the affected worktree's compilation
  database with `configure-cmake` or its specialized build workflow.
- Refresh only the affected worktree when CMake targets, source lists, compiler
  flags, generated headers, dependencies, or build options change. A running
  clangd normally reloads the changed `compile_commands.json`; restart only when
  `status` or a focused query proves that it remains stale.

## Mutation policy

- Navigation and analysis are read-only. Rename, formatting, and code actions
  create transaction previews by default.
- Never pass `--apply`, apply a transaction, undo a transaction, or prune
  backups unless the user explicitly requested that mutation.
- Before apply, inspect the complete WorkspaceEdit and its precondition hashes.
  The transaction engine must reject stale content, paths outside the workspace,
  and symlink escapes. Preserve atomic rollback and undo behavior.
- Do not edit service registries, tokens, clangd indexes, transaction journals,
  or backups manually. Use lifecycle and transaction commands.

## Development and delivery

- Implement and commit small, independently useful stages. Run relevant tests
  before each commit.
- For new files run `git add -N .`, then stage with
  `git add --renormalize .`. Inspect `git diff --cached --check` and the full
  staged diff before committing.
- Keep the runtime dependency-free on Python 3.11+ and preserve Windows, Linux,
  and macOS behavior.
- Keep generated output deterministic. Never commit caches, indexes, service
  state, logs, build output, or editable package metadata.
- Preserve HTTP and CLI JSON schema compatibility or provide an explicit
  versioned migration.
- Add deterministic unit tests for protocol, normalization, lifecycle, and
  transaction changes. Test against a real clangd when changing LSP behavior.
