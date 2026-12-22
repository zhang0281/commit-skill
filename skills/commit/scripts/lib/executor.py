from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import stat
import tempfile

from .coverage import resolve_commit_paths, run_coverage_from_plan
from .errors import ErrorCode, SkillError, ok_payload
from .inventory import parse_porcelain_z_output
from .models import CommitPlan, CommitRun
from .process import git, head_exists
from .signing import current_env, is_gpg_failure, resolve_sign_mode

SOURCE_INDEX_ENV_KEY = "_COMMIT_SKILL_SOURCE_INDEX"


def split_stage_paths(repo_path: str, files: list[str]) -> tuple[list[str], list[str]]:
    existing: list[str] = []
    missing: list[str] = []
    for file in files:
        full_path = Path(repo_path, file)
        if os.path.lexists(full_path):
            existing.append(file)
        else:
            missing.append(file)
    return existing, missing


def raise_stage_error(
    repo_path: str,
    files: list[str],
    result,
    phase: str,
    staging_files: list[str],
    error_code: ErrorCode,
) -> None:
    details = {
        "repo_path": repo_path,
        "files": files,
        "staging_phase": phase,
        "staging_files": staging_files,
    }
    raise SkillError(error_code, result.stderr.strip() or "git staging 失败", details)


def clean_git_env(env: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in env.items() if key != SOURCE_INDEX_ENV_KEY}


def _source_git_env(env: dict[str, str]) -> tuple[dict[str, str], bool]:
    source_index = env.get(SOURCE_INDEX_ENV_KEY, "")
    target_env = clean_git_env(env)
    if not source_index:
        return target_env, False
    source_env = dict(target_env)
    source_env["GIT_INDEX_FILE"] = source_index
    return source_env, True


def _resolve_repo_git_dir(repo_path: str, env: dict[str, str], error_code: ErrorCode) -> Path:
    git_dir = git(repo_path, "rev-parse", "--git-dir", env=env)
    if git_dir.returncode != 0:
        raise SkillError(error_code, git_dir.stderr.strip() or "无法定位 Git 目录", {"repo_path": repo_path})
    resolved = Path(git_dir.stdout.strip())
    if not resolved.is_absolute():
        resolved = Path(repo_path, resolved)
    return resolved


def _resolve_repo_git_path(repo_path: str, subpath: str, env: dict[str, str], error_code: ErrorCode) -> Path:
    result = git(repo_path, "rev-parse", "--git-path", subpath, env=env)
    if result.returncode != 0:
        raise SkillError(error_code, result.stderr.strip() or f"无法定位 Git {subpath}", {"repo_path": repo_path})
    resolved = Path(result.stdout.strip())
    if not resolved.is_absolute():
        resolved = Path(repo_path, resolved)
    return resolved


def _resolve_repo_objects_dir(repo_path: str, env: dict[str, str], error_code: ErrorCode) -> Path:
    override = env.get("GIT_OBJECT_DIRECTORY")
    if override:
        resolved = Path(override)
        return resolved if resolved.is_absolute() else Path(repo_path, resolved)
    return _resolve_repo_git_path(repo_path, "objects", env, error_code)


def _format_git_alternate_dir(path: str) -> str:
    if os.pathsep in path or path.startswith('"'):
        escaped = path.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return path


def _is_dir_writable(path: Path) -> bool:
    if not path.is_dir():
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    if (stat.S_IMODE(st.st_mode) & 0o222) == 0:
        return False
    if hasattr(os, "statvfs") and hasattr(os, "ST_RDONLY"):
        try:
            if os.statvfs(path).f_flag & os.ST_RDONLY:
                return False
        except OSError:
            pass
    return os.access(path, os.W_OK)


def ensure_plan_git_writable(plan: dict[str, object], env: dict[str, str] | None = None) -> None:
    """Fail fast before burning model/AI turns when target .git metadata is read-only."""
    commits = plan.get("commits", [])
    if not commits:
        return
    check_env = clean_git_env(env if env is not None else os.environ.copy())
    seen: set[str] = set()
    readonly_repos: list[dict[str, object]] = []
    for commit in commits:
        repo_path = str(commit.get("repo_path", ""))
        if not repo_path or repo_path in seen:
            continue
        seen.add(repo_path)
        if not os.path.isdir(repo_path):
            continue
        git_dir = _resolve_repo_git_dir(repo_path, check_env, ErrorCode.GIT_DIR_READONLY)
        objects_dir = _resolve_repo_objects_dir(repo_path, check_env, ErrorCode.GIT_DIR_READONLY)
        candidates = [git_dir, objects_dir]
        refs_res = git(repo_path, "rev-parse", "--git-path", "refs", env=check_env)
        if refs_res.returncode == 0 and refs_res.stdout.strip():
            refs_path = Path(refs_res.stdout.strip())
            if not refs_path.is_absolute():
                refs_path = Path(repo_path, refs_path)
            if refs_path.exists():
                candidates.append(refs_path)
        readonly_paths: list[str] = []
        for candidate in candidates:
            if not _is_dir_writable(candidate):
                text = str(candidate)
                if text not in readonly_paths:
                    readonly_paths.append(text)
        if readonly_paths:
            readonly_repos.append(
                {
                    "repo_path": repo_path,
                    "git_dir": str(git_dir),
                    "objects_dir": str(objects_dir),
                    "readonly_paths": readonly_paths,
                }
            )
    if readonly_repos:
        raise SkillError(
            ErrorCode.GIT_DIR_READONLY,
            "目标仓库或其子模块的 Git 元数据目录为只读，无法写入提交对象或更新引用/索引；请在具备 .git 写权限的环境（如沙盒外）重新执行。",
            {
                "readonly_repos": readonly_repos,
                "hint": "当前环境（常见于将 .git 只读挂载的沙盒）禁止写入 .git 或其 objects 目录；请直接在沙盒外执行 commit-session / fast-commit / apply-plan（例如 Antigravity 中首次调用即设置 BypassSandbox: true）。",
            },
        )


def _resolve_repo_index_path(repo_path: str, env: dict[str, str], error_code: ErrorCode) -> Path:
    override = env.get("GIT_INDEX_FILE")
    if override:
        return Path(override)
    index_dir = _resolve_repo_git_dir(repo_path, env, error_code)
    return index_dir / "index" if index_dir.is_dir() else index_dir


@contextmanager
def isolated_index_env(
    repo_path: str,
    base_env: dict[str, str],
    error_code: ErrorCode = ErrorCode.GIT_ADD_FAILED,
    isolate_objects: bool = False,
):
    """Create a temporary Git index (and optional temporary object store) seeded from HEAD."""
    if not os.path.isdir(repo_path):
        yield base_env
        return
    source_index = _resolve_repo_index_path(repo_path, base_env, error_code)
    source_objects = (
        _resolve_repo_objects_dir(repo_path, base_env, error_code).resolve()
        if isolate_objects
        else None
    )
    with tempfile.TemporaryDirectory(prefix="commit-idx-") as tmpdir:
        temp_index = str(Path(tmpdir, "index"))
        isolated = dict(base_env)
        isolated["GIT_INDEX_FILE"] = temp_index
        if source_index.exists():
            isolated[SOURCE_INDEX_ENV_KEY] = str(source_index)
        if source_objects is not None:
            temp_objects = Path(tmpdir, "objects")
            temp_objects.mkdir(parents=True, exist_ok=True)
            isolated["GIT_OBJECT_DIRECTORY"] = str(temp_objects)
            alternates = [_format_git_alternate_dir(str(source_objects))]
            existing_alternates = base_env.get("GIT_ALTERNATE_OBJECT_DIRECTORIES", "")
            if existing_alternates:
                alternates.append(existing_alternates)
            isolated["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = os.pathsep.join(alternates)
        if head_exists(repo_path):
            seeded = git(repo_path, "read-tree", "HEAD", env=clean_git_env(isolated))
            if seeded.returncode != 0:
                raise SkillError(
                    error_code,
                    seeded.stderr.strip() or "无法初始化临时 Git index",
                    {"repo_path": repo_path},
                )
        yield isolated


def _staged_rename_sources(repo_path: str, files: list[str], source_env: dict[str, str]) -> list[str]:
    status = git(repo_path, "status", "--porcelain", "-z", "--untracked-files=no", env=source_env)
    if status.returncode != 0 or not status.stdout:
        return []
    wanted = set(files)
    sources: list[str] = []
    for entry in parse_porcelain_z_output(status.stdout):
        if entry["status"][0] == "R" and entry["path"] in wanted and entry.get("old_path"):
            sources.append(entry["old_path"])
    return sorted(dict.fromkeys(sources))


def _filter_preserved_deletions(
    repo_path: str,
    all_files: list[str],
    existing_files: list[str],
    source_env: dict[str, str],
    error_code: ErrorCode,
) -> tuple[list[str], list[str]]:
    deleted = git(
        repo_path,
        "diff",
        "--cached",
        "--name-only",
        "--diff-filter=D",
        "--no-renames",
        "-z",
        "--",
        *existing_files,
        env=source_env,
    )
    if deleted.returncode != 0:
        raise_stage_error(repo_path, all_files, deleted, "find_staged_deletions", existing_files, error_code)
    deleted_paths = set(deleted.stdout.split("\0")) - {""}
    if not deleted_paths:
        return existing_files, []
    ignored = git(
        repo_path,
        "ls-files",
        "--others",
        "--ignored",
        "--exclude-standard",
        "-z",
        "--",
        *sorted(deleted_paths),
        env=source_env,
    )
    if ignored.returncode != 0:
        raise_stage_error(repo_path, all_files, ignored, "find_ignored_deletions", sorted(deleted_paths), error_code)
    preserved = sorted(deleted_paths.intersection(ignored.stdout.split("\0")) - {""})
    kept = [file for file in existing_files if file not in set(preserved)]
    return kept, preserved


def stage_paths(
    repo_path: str,
    files: list[str],
    env: dict[str, str],
    error_code: ErrorCode = ErrorCode.GIT_ADD_FAILED,
):
    """Stage snapshot paths while retaining deletions of regenerated ignored files."""
    target_env = clean_git_env(env)
    source_env, has_separate_source = _source_git_env(env)
    existing_files, missing_files = split_stage_paths(repo_path, files)
    force_remove_files = _staged_rename_sources(repo_path, files, source_env) if has_separate_source else []
    result = None

    if existing_files:
        existing_files, preserved = _filter_preserved_deletions(
            repo_path, files, existing_files, source_env, error_code
        )
        if has_separate_source and preserved:
            force_remove_files.extend(preserved)

    if existing_files:
        tracked = git(repo_path, "ls-files", "--cached", "-z", "--", *existing_files, env=target_env)
        if tracked.returncode != 0:
            raise_stage_error(repo_path, files, tracked, "find_tracked", existing_files, error_code)
        tracked_paths = set(tracked.stdout.split("\0")) - {""}
        tracked_files = [file for file in existing_files if file in tracked_paths]
        new_files = [file for file in existing_files if file not in tracked_paths]
        if tracked_files:
            # Explicit add rejects an ignored parent directory even for tracked children.
            result = git(repo_path, "add", "--update", "--", *tracked_files, env=target_env)
            if result.returncode != 0:
                raise_stage_error(repo_path, files, result, "update_tracked", tracked_files, error_code)
    else:
        new_files = []

    if new_files:
        result = git(repo_path, "add", "--", *new_files, env=target_env)
        if result.returncode != 0:
            raise_stage_error(repo_path, files, result, "add_existing", new_files, error_code)
    if missing_files:
        result = git(repo_path, "update-index", "--remove", "--", *missing_files, env=target_env)
        if result.returncode != 0:
            raise_stage_error(repo_path, files, result, "remove_missing", missing_files, error_code)
    if force_remove_files:
        deduped_force = sorted(dict.fromkeys(force_remove_files))
        result = git(repo_path, "update-index", "--force-remove", "--", *deduped_force, env=target_env)
        if result.returncode != 0:
            raise_stage_error(repo_path, files, result, "remove_preserved_or_renamed", deduped_force, error_code)
    return result


def stage_files(plan: CommitPlan, env: dict[str, str]):
    return stage_paths(plan.repo_path, plan.files, env)


def unstage_files(plan: CommitPlan, env: dict[str, str]):
    if not plan.files:
        return None
    return git(plan.repo_path, "reset", "HEAD", "--", *plan.files, env=clean_git_env(env))


def sync_committed_paths_to_real_index(
    plan: CommitPlan,
    real_env: dict[str, str],
    rename_sources: list[str],
) -> None:
    if not os.path.isdir(plan.repo_path) or not plan.files:
        return
    sync_paths = sorted(dict.fromkeys([*plan.files, *rename_sources]))
    git(plan.repo_path, "reset", "-q", "HEAD", "--", *sync_paths, env=clean_git_env(real_env))


def commit_attempt(plan: CommitPlan, env: dict[str, str], mode: str):
    cmd = ["commit", *plan.message_args]
    if mode == "signed":
        cmd.insert(1, "-S")
    if mode in {"unsigned", "fallback"}:
        cmd = ["-c", "commit.gpgsign=false", *cmd]
    result = git(plan.repo_path, *cmd, env=clean_git_env(env))
    attempt = {
        "command": ["git", "-C", plan.repo_path, *cmd],
        "returncode": result.returncode,
        "stderr": result.stderr.strip(),
    }
    return result, attempt


def finalize_commit_result(plan: CommitPlan, run: CommitRun) -> CommitRun:
    if run.result.returncode == 0:
        return run
    details = {"repo_path": plan.repo_path, "files": plan.files, "attempts": run.attempts}
    if plan.requested_sign_mode == "signed":
        raise SkillError(ErrorCode.GPG_REQUIRED_FAILED, run.result.stderr.strip() or "signed commit 失败", details)
    if run.fallback_used:
        raise SkillError(ErrorCode.GPG_AUTO_FAILED, run.result.stderr.strip() or "自动签名失败且 fallback 失败", details)
    raise SkillError(ErrorCode.GIT_COMMIT_FAILED, run.result.stderr.strip() or "git commit 失败", details)


def unsigned_commit(plan: CommitPlan, env: dict[str, str]) -> CommitRun:
    result, attempt = commit_attempt(plan, env, "unsigned")
    return finalize_commit_result(plan, CommitRun(result=result, attempts=[attempt], signed=False, fallback_used=False))


def signed_commit(plan: CommitPlan, env: dict[str, str]) -> CommitRun:
    result, attempt = commit_attempt(plan, env, "signed")
    attempts = [attempt]
    if result.returncode == 0:
        return CommitRun(result=result, attempts=attempts, signed=True, fallback_used=False)
    if not is_gpg_failure(result.stderr):
        return finalize_commit_result(plan, CommitRun(result=result, attempts=attempts, signed=False, fallback_used=False))
    if plan.requested_sign_mode == "signed":
        return finalize_commit_result(plan, CommitRun(result=result, attempts=attempts, signed=False, fallback_used=False))
    fallback_result, fallback_attempt = commit_attempt(plan, env, "fallback")
    attempts.append(fallback_attempt)
    return finalize_commit_result(plan, CommitRun(result=fallback_result, attempts=attempts, signed=False, fallback_used=True))


def run_commit(plan: CommitPlan) -> CommitRun:
    env = current_env()
    with isolated_index_env(plan.repo_path, env) as isolated_env:
        source_env, has_source = _source_git_env(isolated_env)
        rename_sources = _staged_rename_sources(plan.repo_path, plan.files, source_env) if has_source else []
        stage_files(plan, isolated_env)
        try:
            if plan.effective_sign_mode == "signed":
                run = signed_commit(plan, isolated_env)
            else:
                run = unsigned_commit(plan, isolated_env)
        except SkillError as exc:
            reset = unstage_files(plan, isolated_env)
            if reset is not None:
                details = dict(exc.details or {})
                details["unstage_attempt"] = {
                    "returncode": reset.returncode,
                    "stderr": reset.stderr.strip(),
                }
                exc.details = details
            raise
        if isolated_env is not env:
            sync_committed_paths_to_real_index(plan, env, rename_sources)
        return run


def _verify_commit_signature(repo_path: str, sha: str, signed: bool) -> dict[str, object]:
    verification_info: dict[str, object] = {"required": signed, "verified": None, "returncode": None, "output": ""}
    if not signed:
        return verification_info
    verification = git(repo_path, "verify-commit", sha)
    verification_output = (verification.stdout + verification.stderr).strip()
    verification_info.update(
        {
            "verified": verification.returncode == 0,
            "returncode": verification.returncode,
            "output": verification_output,
        }
    )
    if verification.returncode != 0:
        raise SkillError(
            ErrorCode.SIGNATURE_VERIFY_FAILED,
            "提交已创建，但 git verify-commit 未通过",
            {"repo_path": repo_path, "sha": sha, "verification": verification_info},
        )
    return verification_info


def apply_plan(
    plan: dict[str, object],
    sign_context: dict[str, object],
    sign_mode_override: str | None = None,
) -> dict[str, object]:
    coverage = run_coverage_from_plan(plan)
    if not coverage["passed"]:
        raise SkillError(ErrorCode.COVERAGE_GAP, "计划 JSON 未覆盖全部改动", coverage)

    requested = sign_mode_override or str(plan.get("requested", {}).get("sign_mode", "auto"))
    results: list[dict[str, object]] = []
    message_coverage_audit = list(plan.get("message_coverage_audit", []))
    if not plan.get("commits"):
        return ok_payload(
            repo=plan["repo"],
            sign_mode=requested,
            effective_sign_mode=requested,
            results=[],
            message_coverage_audit=message_coverage_audit,
            noop=True,
        )
    ensure_plan_git_writable(plan)
    effective_global = resolve_sign_mode(requested, sign_context)
    for commit_entry in plan["commits"]:
        requested_mode = str(commit_entry.get("sign_mode") or requested)
        effective_mode = effective_global if requested_mode == "auto" else resolve_sign_mode(requested_mode, sign_context)
        resolved_files, invalid_paths = resolve_commit_paths(
            plan,
            str(commit_entry["repo_path"]),
            [str(path) for path in commit_entry["paths"]],
        )
        if invalid_paths:
            raise SkillError(
                ErrorCode.COVERAGE_GAP,
                "计划 JSON 包含快照之外的路径",
                {
                    "repo_path": commit_entry["repo_path"],
                    "paths": commit_entry["paths"],
                    "out_of_snapshot_paths": invalid_paths,
                },
            )
        commit_plan = CommitPlan(
            repo_path=str(commit_entry["repo_path"]),
            files=resolved_files,
            commit_type=str(commit_entry["type"]),
            title=str(commit_entry["title"]),
            bullets=[str(item) for item in commit_entry.get("bullets", [])],
            requested_sign_mode=requested_mode,
            effective_sign_mode=effective_mode,
        )
        run = run_commit(commit_plan)
        sha = git(commit_plan.repo_path, "rev-parse", "HEAD").stdout.strip()
        signature_verification = _verify_commit_signature(commit_plan.repo_path, sha, run.signed)
        result_item: dict[str, object] = {
            "id": commit_entry.get("id", ""),
            "repo_path": commit_plan.repo_path,
            "paths": commit_plan.files,
            "sha": sha,
            "signed": run.signed,
            "fallback_used": run.fallback_used,
            "signature_verification": signature_verification,
            "attempts": run.attempts,
            "stdout": run.result.stdout.strip(),
        }
        if "unit_ids" in commit_entry:
            result_item["unit_ids"] = list(commit_entry["unit_ids"])
        results.append(result_item)

    return ok_payload(
        repo=plan["repo"],
        sign_mode=requested,
        effective_sign_mode=effective_global,
        results=results,
        message_coverage_audit=message_coverage_audit,
    )
