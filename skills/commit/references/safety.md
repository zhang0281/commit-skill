# Safety Boundary

Read this before manual Git recovery, when an unexpected command seems necessary, or when inspecting staging isolation.

## Allowed Git/GPG actions

The skill scripts may use only:

- `git status --porcelain -z` (for root, submodules, and staged rename inspection)
- `git diff --name-status` / `git diff --stat` / `git diff --no-ext-diff --no-color --unified=3` for read-only fact gathering
- `git diff --cached --check` on an isolated temporary index for preflight whitespace/conflict checks
- `git diff --cached --name-only --diff-filter=D --no-renames -z` to identify staged deletions
- `git ls-files --others --ignored --exclude-standard -z` to identify regenerated ignored files
- `git ls-files --others --exclude-standard -z` to locate untracked snapshot paths (symlinks are inspected via `os.readlink`, never dereferenced)
- `git ls-files --cached -z -- <files>` to separate tracked paths from new files
- `git read-tree HEAD` on a private temporary `GIT_INDEX_FILE` to seed an isolated commit index
- `git log`
- `git config --get <key>`
- `git rev-parse`
- `git branch --show-current`
- `git add -- <files>` (on isolated `GIT_INDEX_FILE`)
- `git add --update -- <tracked-files>` (on isolated `GIT_INDEX_FILE` to stage tracked snapshot paths inside ignored directories)
- `git update-index --remove` / `git update-index --force-remove` (on isolated `GIT_INDEX_FILE` for missing, renamed-source, or preserved ignored deletions)
- `git commit -m` / `git commit -S -m` / `git -c commit.gpgsign=false commit -m` (against isolated `GIT_INDEX_FILE`)
- `git verify-commit <sha>` to verify signed commits immediately after creation
- `git reset -q HEAD -- <committed-files>` to synchronize committed paths back to the real index without disturbing excluded staged files
- `git reset HEAD -- <file>` on failure cleanup when operating on an index
- `git submodule status`
- `git -C /absolute/path ...`
- `gpgconf --launch gpg-agent`
- `gpg --list-secret-keys --keyid-format LONG`

## Forbidden actions

Never perform:

- `git restore`
- `git checkout -- <file>`
- `git reset --hard|--mixed|--soft`
- `git clean`
- `git rm`
- any `--force` / `-f` on worktree-mutating Git commands
- permanently disabling repo/global GPG signing
- editing working tree file contents as part of `$commit`

## Isolation & failure hygiene

- Both preflight and executor build each commit inside a private temporary `GIT_INDEX_FILE` seeded from `HEAD`. Pre-staged files excluded by `--include` / `--exclude` are never included in the commit and remain intact in the real `.git/index`.
- `preflight` additionally isolates `GIT_OBJECT_DIRECTORY` into the temporary directory while keeping the real object store in `GIT_ALTERNATE_OBJECT_DIRECTORIES`, so `git diff --cached --check` never writes loose blobs into `.git/objects` (root or submodules) and works even against a read-only `.git`.
- Write flows (`commit-session`, `fast-commit`, `apply-plan`, non-dry-run `commit`) verify `.git` / `objects` / `refs` writability upfront and fail fast with `GIT_DIR_READONLY` before invoking model endpoints or waiting for stdin. In hosts whose standard sandbox mounts `.git` read-only, isolates `~/.gnupg`, or blocks network access (such as Antigravity), invoke write flows and `doctor --probe` outside the sandbox on the first call (`BypassSandbox: true`), while keeping static `doctor` and `/tmp/commit-messages-*.json` file preparation sandboxed.
- Preserve an existing staged deletion when the same path reappears as an ignored untracked file; leave the local generated file intact on disk.
- If `git commit` fails, the temporary index directory is discarded automatically, leaving the real `.git/index` untouched.
