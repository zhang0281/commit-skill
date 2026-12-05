# Submodule Rules

Read this when plan includes `submodule_internal` or submodule gitlink updates, when include/exclude touches submodule paths, or when coverage reports submodule gaps.

## Commit kinds & structure

`plan` emits submodule commits across repository boundaries:

1. `submodule_internal`
   - `repo_path` is the submodule's absolute repo path.
   - `paths` are dirty files inside that submodule (scanned via `git status --porcelain -z` so non-ASCII and space-containing paths are preserved accurately).
   - Must run before any parent repo commit that records the submodule pointer.
2. Parent pointer update (`kind: "repo"`, `id: "repo:submodule-pointers"` or merged into `repo:single` / `unit_ids`)
   - `repo_path` is the parent repo.
   - `paths` contain the submodule gitlink path, e.g. `vendor/lib`.
   - Records the child `HEAD` in the parent repo.

## Ordering

- Always commit `submodule_internal` before any parent repository commit whose `paths` include that dirty submodule.
- Pointer updates for multiple submodules are merged into the root pointer unit / commit by default.
- Both `validate_plan_file` and `apply-plan` enforce ordering for `submodule_pointer` and `repo` commits alike; wrong order raises `PLAN_FILE_INVALID`.

## Include / exclude

- `--include` / `--exclude` matches root paths, submodule paths (`vendor/sub`), or explicit submodule-prefixed inner paths (`vendor/sub/inner.py`).
- Bare root filenames (e.g. `--include README.md`) match only the root repository and will not accidentally pull in `vendor/sub/README.md`.
- Excluding `vendor/sub` excludes its dirty files and pointer/ahead update.
- Including `vendor/sub/inner.py` commits only `inner.py` inside `vendor/sub` plus the updated parent gitlink; remaining excluded dirty files inside `vendor/sub` are tracked in `initial_state` so `postflight` reports `snapshot_clean=true` while listing them in `remaining_changes`.

## Coverage fields

- `coverage_baseline.submodule_changes[]`: submodule dirty-file snapshot and fingerprints.
- `coverage_baseline.required_pointer_updates[]`: parent gitlink updates required by dirty/ahead/pointer changes.
- `submodule_uncovered`: internal dirty files not assigned to a submodule commit.
- `missing_pointer_updates`: child changes exist but parent pointer path is not planned.
- `out_of_snapshot_submodule_paths`: planned paths not in the initial submodule snapshot.
