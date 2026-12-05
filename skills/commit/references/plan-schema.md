# Plan JSON Schema

Read this when inspecting `/tmp/commit-plan-<repo_hash>.json`, fixing coverage gaps, or understanding `candidate_units` / `unit_ids` grouping. Default fast path uses `commit-session`; `/tmp/commit-messages-<random>.json` + `fast-commit` is the non-interactive fallback.

## Core shape

```json
{
  "schema_version": 1,
  "tool": "commit-skill",
  "repo": "/abs/repo",
  "branch": "main",
  "requested": {
    "split_mode": "auto",
    "sign_mode": "auto"
  },
  "sign_context": {},
  "inventory": {},
  "commits": [
    {
      "id": "repo:single",
      "kind": "repo",
      "repo_path": "/abs/repo",
      "paths": ["README.md", "src/app.py"],
      "category": "mixed",
      "type": "",
      "title": "",
      "bullets": [],
      "type_hint": "chore",
      "title_hint": "整理本次改动",
      "bullet_hints": ["..."],
      "sign_mode": "auto",
      "effective_sign_mode_hint": "signed"
    }
  ],
  "candidate_units": [
    {
      "unit_id": "u1",
      "scope": "src:auth",
      "category": "code",
      "paths": ["src/auth.py", "tests/test_auth.py"]
    },
    {
      "unit_id": "u2",
      "scope": "src:export",
      "category": "code",
      "paths": ["src/export.py", "tests/test_export.py"]
    }
  ],
  "split_policy": "auto-single-first",
  "exclude": [],
  "coverage_baseline": {
    "root_changed_files": ["src/auth.py", "tests/test_auth.py", "src/export.py", "tests/test_export.py"],
    "root_fingerprints": [],
    "explicit_excluded_files": [],
    "excluded_submodules": [],
    "submodule_changes": [],
    "required_pointer_updates": []
  }
}
```

`candidate_units` and `split_policy` are present only when multiple functional units exist (`split_mode=auto`) or when `split_mode=split` produces 2+ coupled units.

## Editable fields in message JSON

AI may provide only semantic message fields (never `paths`, `repo_path`, `sign_mode`, or `coverage_baseline`):

- `id`: candidate commit id (`repo:single`, `submodule-internal:<path>`, `repo:submodule-pointers`, or `repo:u1`) when keeping the planned commit structure.
- `unit_ids`: non-empty string array of `unit_id` values from `candidate_units` when splitting orthogonal concerns or merging coupled units across root commits. Across all root commit entries, `unit_ids` must form an exact partition of `candidate_units` (mutually disjoint, union equals all `unit_id`s). Any `submodule-internal:*` commits must still come first by exact `id`.
- `type`: one of `feat|fix|docs|refactor|test|chore|style|perf`.
- `title`: non-empty Chinese Conventional Commit title body after `type:`.
- `bullets`: string array rendered as `- <bullet>` lines in the commit body.

## Snapshot constraints

- `paths` are relative to each commit's `repo_path`.
- Every planned path must resolve into `coverage_baseline`.
- New paths added after `plan` are out-of-snapshot and must not be included.
- Same path may not appear in more than one commit for the same `repo_path`.
- Any root commit containing a dirty submodule path must appear after that submodule's `submodule_internal` commit (`PLAN_FILE_INVALID` otherwise).
- `coverage_baseline.root_fingerprints` and submodule fingerprints detect same-path content drift; if drift appears, rerun `plan`.
- `repo_path` must be root repo or a submodule repo recorded in `coverage_baseline.submodule_changes`.

## Session-only gates

`commit-session` adds runtime fields without changing the immutable plan schema:

- `phase=prepared.preflight`: isolated temporary-index `git diff --check` result and running root `.commit-skill.json` test commands.
- `phase=prepared.message_template.commits[].diff_summary`: includes `outline` (all changed files and hunk symbols), `detail_guidance`, and fair-quota `semantic_diff`.
- `phase=complete.preflight`: final test results.
- `phase=complete.results[].signature_verification`: `git verify-commit` result when a signed commit was made.
- `phase=complete.postflight`: final inventory, remaining dirty paths, and `post_snapshot_changes` with fingerprints/reasons.

The optional root-repository `.commit-skill.json` has this shape:

```json
{
  "preflight": {
    "commands": [
      {"name": "unit-tests", "argv": ["python3", "-m", "unittest"], "timeout_seconds": 120}
    ]
  }
}
```

Commands are argv arrays run only from the root repository (never read from submodules). `git diff --check` runs regardless of this file.
