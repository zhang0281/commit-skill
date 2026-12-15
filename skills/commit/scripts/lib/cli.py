from __future__ import annotations

import argparse
from pathlib import Path

from .cli_parsers import build_cli_parser
from .coverage import load_plan_file, run_coverage_from_args, run_coverage_from_plan, validate_plan_file
from .errors import ErrorCode, SkillError, error_payload, ok_payload
from .executor import apply_plan, ensure_plan_git_writable
from .inventory import build_inventory, changed_file_paths, expand_targets, fingerprint_paths
from .messages import build_message_template, load_message_file, merge_message_file
from .model_backend import generate_messages, probe_model
from .model_config import doctor_report, require_usable_model_config
from .planner import build_plan
from .postflight import build_postflight, capture_dirty_state
from .preflight import cancel_preflight, finish_preflight, start_preflight
from .process import repo_root
from .session_io import (
    FAST_MESSAGES_DIR,
    FAST_MESSAGES_FILE_PATTERN,
    MODEL_RETRY_COUNT,
    allocate_temp_json,
    canonical_value,
    default_plan_file,
    default_session_plan_file,
    generate_custom_plan_with_retry,
    maybe_write_output,
    merge_session_messages,
    model_failure_after_retries,
    model_fallback_payload,
    muted_stdin_echo,
    read_session_messages,
    validate_fast_messages_file,
    write_json_file,
    write_session_payload,
)
from .signing import detect_signing, signed_signing_context, unsigned_signing_context


def _remove_temp_file(path: str) -> bool:
    try:
        Path(path).unlink()
        return True
    except OSError:
        return False


def plan_summary(plan_payload: dict[str, object], plan_file: str | None = None) -> dict[str, object]:
    inventory = plan_payload["inventory"]
    candidates = []
    for commit in plan_payload["commits"]:
        candidates.append(
            {
                "id": commit["id"],
                "kind": commit["kind"],
                "category": commit.get("category", ""),
                "repo_path": commit["repo_path"],
                "paths_count": len(commit["paths"]),
                "paths_preview": commit["paths"][:6],
                "type_hint": commit.get("type_hint", ""),
                "title_hint": commit.get("title_hint", ""),
            }
        )
    summary: dict[str, object] = {
        "ok": plan_payload["ok"],
        "error_code": plan_payload["error_code"],
        "exit_code": plan_payload["exit_code"],
        "repo": plan_payload["repo"],
        "branch": plan_payload["branch"],
        "plan_file": plan_file,
        "requested": plan_payload["requested"],
        "sign_context": plan_payload["sign_context"],
        "changed_count": len(inventory["changed_files"]),
        "root_changed_count": len(inventory["root_changed_files"]),
        "submodule_count": len(inventory["submodules"]),
        "candidate_count": len(plan_payload["commits"]),
        "top_level_groups": list(inventory["top_level_groups"].keys()),
        "candidate_commits": candidates,
        "message_only": True,
        "plan_editing_allowed": False,
    }
    if "candidate_units" in plan_payload:
        summary["split_policy"] = plan_payload.get("split_policy", "auto-single-first")
        summary["candidate_unit_count"] = len(plan_payload["candidate_units"])
    return summary


def command_inventory(args: argparse.Namespace) -> int:
    repo = repo_root(args.repo)
    payload = ok_payload(**build_inventory(repo, args.include, args.exclude, args.split_mode, args.sign_mode))
    maybe_write_output(payload, args.out)
    return 0


def command_doctor(args: argparse.Namespace) -> int:
    report = doctor_report()
    if report["mode"] == "custom-api" and not report["active"]:
        raise SkillError(
            ErrorCode.MODEL_CONFIG_INVALID,
            "自定义模型环境变量不完整或无效",
            {"config": report},
        )
    if getattr(args, "probe", False):
        if report["mode"] == "existing":
            report["probe"] = {"status": "skipped", "reason": "未配置 custom-api"}
        else:
            config = require_usable_model_config()
            assert config is not None
            try:
                report["probe"] = probe_model(config)
            except SkillError as exc:
                probe_details = {"status": "failed", "error_code": exc.name, "message": exc.message}
                if exc.details:
                    probe_details.update({key: value for key, value in exc.details.items() if key != "config"})
                raise SkillError(exc.code, "模型探测失败", {"config": report, "probe": probe_details}) from exc
    maybe_write_output(ok_payload(config=report), args.out)
    return 0


def build_snapshot_plan(repo: str, args: argparse.Namespace, plan_file: str) -> dict[str, object]:
    full_payload = ok_payload(
        **build_plan(
            repo,
            args.include,
            args.exclude,
            args.split_mode,
            args.sign_mode,
            lazy_signing=True,
        )
    )
    write_json_file(full_payload, plan_file)
    return full_payload


def signing_context_for_apply(repo: str, requested_sign_mode: str) -> dict[str, object]:
    if requested_sign_mode == "unsigned":
        return unsigned_signing_context()
    if requested_sign_mode == "signed":
        return signed_signing_context()
    return detect_signing(repo, requested_sign_mode if requested_sign_mode != "auto" else None)


def apply_with_session_gates(
    plan: dict[str, object],
    sign_context: dict[str, object],
    sign_mode: str,
    preflight_run,
    initial_state: dict[str, dict[str, object]],
) -> dict[str, object]:
    preflight = finish_preflight(preflight_run)
    payload = apply_plan(plan, sign_context, sign_mode_override=sign_mode)
    payload["preflight"] = preflight
    payload["postflight"] = build_postflight(plan, initial_state)
    return payload


def _complete_noop_session(
    args: argparse.Namespace,
    validated_plan: dict[str, object],
    initial_state: dict[str, dict[str, object]],
    plan_file: str,
    auto_plan_file: bool,
) -> int:
    preflight_run = start_preflight(validated_plan)
    try:
        payload = apply_with_session_gates(validated_plan, {}, args.sign_mode, preflight_run, initial_state)
    except Exception:
        cancel_preflight(preflight_run)
        raise
    finally:
        plan_removed = _remove_temp_file(plan_file) if auto_plan_file else False
    payload.update(
        {
            "phase": "complete",
            "plan_file": plan_file,
            "plan_file_removed": plan_removed,
            "noop": True,
        }
    )
    write_session_payload(payload, args.out)
    return 0


def _resolve_session_plan(
    args: argparse.Namespace,
    validated_plan: dict[str, object],
    model_config,
    message_template: dict[str, object],
) -> tuple[dict[str, object], dict[str, object], str, dict[str, object] | None]:
    if not model_config:
        message_payload = read_session_messages()
        plan = merge_session_messages(validated_plan, message_payload, custom_model=False)
        return plan, message_payload, "stdin", None

    plan, message_payload, failures = generate_custom_plan_with_retry(
        validated_plan,
        model_config,
        message_template,
        generator=generate_messages,
    )
    if plan is not None and message_payload is not None:
        return plan, message_payload, "custom-model", None

    if getattr(args, "require_custom_model", False):
        raise model_failure_after_retries(failures)
    fallback = model_fallback_payload(failures)
    write_session_payload(fallback, args.out)
    message_payload = read_session_messages()
    plan = merge_session_messages(validated_plan, message_payload, custom_model=False)
    return plan, message_payload, "stdin", fallback


def command_plan(args: argparse.Namespace) -> int:
    repo = repo_root(args.repo)
    plan_file = args.out or default_plan_file(repo)
    full_payload = build_snapshot_plan(repo, args, plan_file)
    if getattr(args, "summary_only", False):
        maybe_write_output(plan_summary(full_payload, plan_file), None)
        return 0
    maybe_write_output(full_payload, None)
    return 0


def command_prepare(args: argparse.Namespace) -> int:
    """Build the immutable plan and the AI-only message template in one pass."""
    repo = repo_root(args.repo)
    plan_file = args.out or default_plan_file(repo)
    full_payload = build_snapshot_plan(repo, args, plan_file)
    template = build_message_template(full_payload)
    maybe_write_output(
        {
            "ok": full_payload["ok"],
            "error_code": full_payload["error_code"],
            "exit_code": full_payload["exit_code"],
            "plan_file": plan_file,
            "summary": plan_summary(full_payload, plan_file),
            "message_template": template,
        },
        None,
    )
    return 0


def command_fast_commit(args: argparse.Namespace) -> int:
    """Prepare a fresh snapshot, merge AI messages, and apply it atomically."""
    repo = repo_root(args.repo)
    plan_file = args.plan_file or default_plan_file(repo)
    validate_fast_messages_file(args.messages_file)
    if canonical_value(plan_file) == canonical_value(args.messages_file):
        raise SkillError(
            ErrorCode.INVALID_ARGUMENT,
            "--plan-file 与 --messages-file 不得指向同一路径",
            {"plan_file": plan_file, "messages_file": args.messages_file},
        )
    full_payload = build_snapshot_plan(repo, args, plan_file)
    if full_payload.get("commits"):
        ensure_plan_git_writable(full_payload)
    initial_state = capture_dirty_state(repo, full_payload["inventory"])
    preflight_run = start_preflight(full_payload)
    try:
        plan = merge_message_file(
            validate_plan_file(full_payload, require_messages=False),
            load_message_file(args.messages_file),
        )
        sign_context = signing_context_for_apply(repo, args.sign_mode) if plan.get("commits") else {}
        payload = apply_with_session_gates(plan, sign_context, args.sign_mode, preflight_run, initial_state)
    except Exception:
        cancel_preflight(preflight_run)
        raise
    payload["plan_file"] = plan_file
    maybe_write_output(payload, args.out)
    return 0


def command_commit_session(args: argparse.Namespace) -> int:
    """Keep one process alive while the AI supplies the message JSON on stdin."""
    model_config = require_usable_model_config()
    if getattr(args, "require_custom_model", False) and model_config is None:
        raise SkillError(
            ErrorCode.MODEL_CONFIG_INVALID,
            "已要求 custom model，但当前进程未继承完整的 commit_* 环境变量",
            {"hint": "请在导出环境变量的全新 login shell 中重试，或重启 Codex/Claude"},
        )
    repo = repo_root(args.repo)
    auto_plan_file = not bool(args.plan_file)
    plan_file = args.plan_file or default_session_plan_file(repo)
    try:
        full_payload = build_snapshot_plan(repo, args, plan_file)
        validated_plan = validate_plan_file(full_payload, require_messages=False)
        initial_state = capture_dirty_state(repo, full_payload["inventory"])
        if not full_payload["commits"]:
            return _complete_noop_session(args, validated_plan, initial_state, plan_file, auto_plan_file)

        ensure_plan_git_writable(validated_plan)
        message_template = build_message_template(full_payload)
        preflight_run = start_preflight(validated_plan)
    except Exception:
        if auto_plan_file:
            _remove_temp_file(plan_file)
        raise

    messages_file = allocate_temp_json("commit-messages-")
    prepared: dict[str, object] = {
        "phase": "prepared",
        "ok": True,
        "error_code": ErrorCode.OK.name,
        "exit_code": int(ErrorCode.OK),
        "plan_file": plan_file,
        "messages_file": messages_file,
        "summary": plan_summary(full_payload, plan_file),
        "message_template": message_template,
        "preflight": preflight_run.prepared_summary(),
        "message_source": "custom-model" if model_config else "stdin",
    }
    if model_config:
        prepared["model_config"] = model_config.public_summary()
    write_session_payload(prepared, args.out)

    try:
        plan, message_payload, message_source, message_fallback = _resolve_session_plan(
            args,
            validated_plan,
            model_config,
            message_template,
        )
        write_json_file(message_payload, messages_file)
        sign_context = signing_context_for_apply(repo, args.sign_mode)
        payload = apply_with_session_gates(plan, sign_context, args.sign_mode, preflight_run, initial_state)
    except Exception:
        cancel_preflight(preflight_run)
        raise
    finally:
        messages_file_removed = _remove_temp_file(messages_file)
        plan_file_removed = _remove_temp_file(plan_file) if auto_plan_file else False
    payload.update(
        {
            "phase": "complete",
            "plan_file": plan_file,
            "plan_file_removed": plan_file_removed,
            "messages_file": messages_file,
            "messages_file_removed": messages_file_removed,
            "message_source": message_source,
        }
    )
    if message_fallback:
        payload["message_fallback"] = message_fallback
    write_session_payload(payload, args.out)
    return 0


def command_coverage(args: argparse.Namespace) -> int:
    if args.plan_file:
        plan = validate_plan_file(load_plan_file(args.plan_file), require_messages=False)
        messages_file = getattr(args, "messages_file", None)
        if messages_file:
            plan = merge_message_file(plan, load_message_file(messages_file))
        payload = ok_payload(**run_coverage_from_plan(plan))
        maybe_write_output(payload, args.out)
        return 0 if payload["passed"] else int(ErrorCode.COVERAGE_GAP)

    repo = repo_root(args.repo)
    changed = changed_file_paths(repo)
    payload = ok_payload(repo=repo, **run_coverage_from_args(changed, args.planned, args.exclude))
    maybe_write_output(payload, args.out)
    return 0 if payload["passed"] else int(ErrorCode.COVERAGE_GAP)


def command_message_template(args: argparse.Namespace) -> int:
    plan = validate_plan_file(load_plan_file(args.plan_file), require_messages=False)
    payload = ok_payload(**build_message_template(plan))
    maybe_write_output(payload, args.out)
    return 0


def command_apply_plan(args: argparse.Namespace) -> int:
    messages_file = getattr(args, "messages_file", None)
    plan = validate_plan_file(load_plan_file(args.plan_file), require_messages=not bool(messages_file))
    if messages_file:
        plan = merge_message_file(plan, load_message_file(messages_file))
    repo = repo_root(args.repo or str(plan["repo"]))
    if repo != plan["repo"]:
        raise SkillError(
            ErrorCode.PLAN_FILE_INVALID,
            "--repo 与计划 JSON 中的 repo 不一致",
            {"repo": repo, "plan_repo": plan["repo"]},
        )
    requested_sign_mode = args.sign_mode
    if requested_sign_mode == "auto":
        requested_sign_mode = str(plan.get("requested", {}).get("sign_mode", "auto"))
    sign_context = signing_context_for_apply(repo, requested_sign_mode) if plan.get("commits") else {}
    apply_sign_mode = None if args.sign_mode == "auto" else args.sign_mode
    payload = apply_plan(plan, sign_context, sign_mode_override=apply_sign_mode)
    maybe_write_output(payload, args.out)
    return 0


def build_manual_commit_plan(repo: str, args: argparse.Namespace) -> dict[str, object]:
    files = expand_targets(changed_file_paths(repo), args.file)
    return {
        "repo": repo,
        "requested": {"sign_mode": args.sign_mode},
        "commits": [
            {
                "id": "manual:commit",
                "repo_path": repo,
                "paths": files,
                "type": args.type,
                "title": args.title,
                "bullets": args.bullet,
                "sign_mode": args.sign_mode,
            }
        ],
        "coverage_baseline": {
            "root_changed_files": files,
            "root_fingerprints": fingerprint_paths(repo, files),
            "explicit_excluded_files": [],
            "submodule_changes": [],
            "required_pointer_updates": [],
        },
        "exclude": [],
    }


def command_commit(args: argparse.Namespace) -> int:
    repo = repo_root(args.repo)
    plan = build_manual_commit_plan(repo, args)
    sign_context = signing_context_for_apply(repo, args.sign_mode)
    if args.dry_run:
        payload = ok_payload(repo=repo, dry_run=True, sign_context=sign_context, plan=plan)
        maybe_write_output(payload, args.out)
        return 0
    payload = apply_plan(plan, sign_context, sign_mode_override=args.sign_mode)
    maybe_write_output(payload, args.out)
    return 0


def build_parser() -> argparse.ArgumentParser:
    return build_cli_parser(
        {
            "inventory": command_inventory,
            "doctor": command_doctor,
            "plan": command_plan,
            "prepare": command_prepare,
            "fast-commit": command_fast_commit,
            "commit-session": command_commit_session,
            "coverage": command_coverage,
            "message-template": command_message_template,
            "apply-plan": command_apply_plan,
            "commit": command_commit,
        }
    )


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except SkillError as exc:
        if getattr(args, "command", None) == "commit-session":
            write_session_payload(error_payload(exc), getattr(args, "out", None))
        else:
            maybe_write_output(error_payload(exc), getattr(args, "out", None))
        return int(exc.code)
