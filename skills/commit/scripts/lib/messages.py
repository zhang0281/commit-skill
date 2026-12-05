from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

from .coverage import validate_message_fields, validate_plan_file
from .errors import ErrorCode, SkillError
from .inventory import classify_path, top_level_groups
from .process import diff_name_status, diff_outline_lines, diff_stat_lines, semantic_diff_excerpt
from .units import validate_and_expand_unit_commits

MESSAGE_SCHEMA_VERSION = 1
TEMPLATE_ONLY_KEYS = {
    "kind",
    "scope_hint",
    "paths_count",
    "paths_preview",
    "diff_summary",
    "type_hint",
    "title_hint",
    "bullet_hints",
    "must_cover",
}
ALLOWED_MESSAGE_KEYS = {"id", "unit_ids", "type", "title", "bullets"} | TEMPLATE_ONLY_KEYS
MAX_SCOPE_LABELS = 3


def format_cn_list(items: list[str]) -> str:
    values = [item for item in items if item]
    if not values:
        return ""
    if len(values) == 1:
        return values[0]
    if len(values) == 2:
        return f"{values[0]}、{values[1]}"
    return "、".join(values[:-1]) + f"、{values[-1]}"


def scope_labels(paths: list[str]) -> list[str]:
    groups = list(top_level_groups(paths))
    return groups[:MAX_SCOPE_LABELS]


def category_labels(paths: list[str], pointer_paths: set[str]) -> list[str]:
    labels: list[str] = []
    root_paths = [path for path in paths if path not in pointer_paths]
    categories = {classify_path(path) for path in root_paths}
    mapping = {"docs": "文档", "tests": "测试", "config": "配置", "code": "代码"}
    for key in ("docs", "tests", "config", "code"):
        if key in categories:
            labels.append(mapping[key])
    if any(path in pointer_paths for path in paths):
        labels.append("子模块引用")
    return labels


def build_commit_must_cover(plan: dict[str, object], commit: dict[str, object]) -> dict[str, object]:
    paths = [str(path) for path in commit.get("paths", [])]
    pointer_paths = {
        str(item["submodule_path"])
        for item in plan.get("coverage_baseline", {}).get("required_pointer_updates", [])
    }
    bullets: list[str] = []
    commit_id = str(commit.get("id", ""))
    kind = str(commit.get("kind", "repo"))
    submodule_path = str(commit.get("submodule_path", ""))

    if kind == "submodule_internal" and submodule_path:
        bullets.append(f"涉及子模块 {submodule_path}")
        bullets.append(f"处理子模块 {submodule_path} 内部 {len(paths)} 个文件改动")
    else:
        labels = scope_labels(paths)
        all_groups = list(top_level_groups(paths))
        if labels:
            suffix = "" if len(set(labels)) == len(labels) == len(all_groups) else f" 等 {len(all_groups)} 处路径"
            bullets.append(f"涉及 {format_cn_list(labels)}{suffix}")
        root_paths = [path for path in paths if path not in pointer_paths]
        if root_paths:
            bullets.append(f"处理 {len(root_paths)} 个根仓文件改动")
        pointer_count = len([path for path in paths if path in pointer_paths])
        if pointer_count:
            bullets.append(f"同步 {pointer_count} 个子模块 gitlink 指针")

    labels = category_labels(paths, pointer_paths)
    if labels:
        bullets.append(f"包含 {format_cn_list(labels)} 改动")

    deduped: list[str] = []
    for bullet in bullets:
        if bullet and bullet not in deduped:
            deduped.append(bullet)
    return {
        "id": commit_id,
        "bullets": deduped,
        "recommended_max_bullets": max(2, len(deduped)),
    }


def apply_message_coverage(plan: dict[str, object]) -> dict[str, object]:
    audited = deepcopy(plan)
    audits: list[dict[str, object]] = []
    for commit in audited.get("commits", []):
        must_cover = build_commit_must_cover(audited, commit)
        existing_bullets = [str(item) for item in commit.get("bullets", [])]
        if existing_bullets:
            commit["must_cover"] = must_cover
            audits.append(
                {
                    "id": str(commit.get("id", "")),
                    "auto_appended_bullets": [],
                    "final_bullets": existing_bullets,
                    "skipped_reason": "AI 已提供语义 bullets，跳过结构性兜底追加",
                }
            )
        else:
            combined = "\n".join([str(commit.get("title", "")), *existing_bullets])
            missing = [bullet for bullet in must_cover["bullets"] if bullet not in combined]
            for bullet in missing:
                if bullet not in existing_bullets:
                    existing_bullets.append(bullet)
            commit["bullets"] = existing_bullets
            commit["must_cover"] = must_cover
            audits.append(
                {
                    "id": str(commit.get("id", "")),
                    "auto_appended_bullets": missing,
                    "final_bullets": existing_bullets,
                }
            )
    audited["message_coverage_audit"] = audits
    return audited


def load_message_file(path: str) -> dict[str, object]:
    message_path = Path(path)
    if not message_path.exists():
        raise SkillError(ErrorCode.MESSAGE_FILE_INVALID, "提交消息 JSON 文件不存在", {"messages_file": path})
    try:
        data = json.loads(message_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SkillError(ErrorCode.MESSAGE_FILE_INVALID, f"提交消息 JSON 解析失败: {exc}", {"messages_file": path}) from exc
    if not isinstance(data, dict):
        raise SkillError(ErrorCode.MESSAGE_FILE_INVALID, "提交消息 JSON 顶层必须为对象", {"messages_file": path})
    return data


def _detail_guidance(paths: list[str]) -> str:
    group_count = len(top_level_groups(paths))
    if len(paths) >= 4 or group_count >= 2:
        return "单提交收敛多文件/多模块改动：请按模块或职责分点详述具体变更内容、动机与影响面（建议 3~7 条语义 bullets）。"
    return "精炼描述核心意图与关键行为变化（建议 1~3 条语义 bullets）。"


def build_diff_summary(repo_path: str, paths: list[str], *, diff_limit: int = 24000) -> dict[str, object]:
    stat_lines = diff_stat_lines(repo_path, paths)
    name_status = diff_name_status(repo_path, paths)
    status_map = {"A": "新增", "M": "修改", "D": "删除", "R": "重命名", "C": "复制"}
    file_actions = []
    for entry in name_status:
        action = status_map.get(entry["status"][0], "变更")
        if entry.get("old_path"):
            file_actions.append(f"{action} {entry['old_path']} -> {entry['path']}")
        else:
            file_actions.append(f"{action} {entry['path']}")
    return {
        "stat_lines": stat_lines,
        "file_actions": file_actions[:40],
        "summary": "; ".join(file_actions[:12]) if file_actions else "",
        "outline": diff_outline_lines(repo_path, paths),
        "detail_guidance": _detail_guidance(paths),
        "semantic_diff": semantic_diff_excerpt(repo_path, paths, limit=diff_limit),
    }


def _template_rules(split_policy: str, has_units: bool) -> list[str]:
    base = [
        "title 只写 Conventional Commit 冒号后的中文标题正文，需要准确概括本次变更的核心意图。",
        "bullets 为字符串数组；基于 diff_summary.outline 与 semantic_diff 提炼详尽语义（做了什么、为什么做、影响面），而非罗列路径或计数。",
        "禁止直接使用 '涉及 X'、'处理 N 个文件改动'、'包含 X 改动' 这类结构性描述作为 bullets。",
        "type 应根据变更实质选择：新功能用 feat，修复用 fix，文档用 docs，重构用 refactor，测试用 test，杂项用 chore。",
    ]
    if not has_units:
        return [
            "只填写 commits[].id/type/title/bullets。",
            "不得新增、删除、合并、拆分或重排 commit；单提交涉及多模块时请通过 3~7 条具体语义 bullets 完整展开各部分变更。",
            *base,
        ]
    if split_policy == "split":
        return [
            "当前显式要求拆分提交：可按 commits[].id 逐条填写，或用 commits[].unit_ids 对全部 candidate_units 做不重不漏归并（同源源码与测试须保持在同一提交）。",
            "子模块内部提交（submodule-internal:*）必须保留原 id 且排在根仓提交之前；禁止传入 paths 等越权字段。",
            *base,
        ]
    return [
        "默认收敛为 1 个详尽的根仓原子提交：优先保留 id='repo:single' 并用 3~7 条语义 bullets 分点详述各模块变更。",
        "仅当 candidate_units 之间明显正交、互不相关且无法用单一标题诚实概括时，才改用 commits[].unit_ids 对全部 candidate_units 做不重不漏拆分（submodule-internal:* 仍须保留原 id 在前）。",
        *base,
    ]


def _build_unit_templates(repo: str, units: list[dict[str, object]]) -> list[dict[str, object]]:
    per_unit_limit = max(3000, 18000 // max(1, len(units)))
    items: list[dict[str, object]] = []
    for unit in units:
        paths = [str(path) for path in unit.get("paths", [])]
        items.append(
            {
                "unit_id": str(unit["unit_id"]),
                "scope": str(unit.get("scope", "repo")),
                "category": str(unit.get("category", "mixed")),
                "paths_count": len(paths),
                "paths_preview": paths[:20],
                "diff_summary": build_diff_summary(repo, paths, diff_limit=per_unit_limit),
            }
        )
    return items


def build_message_template(plan: dict[str, object]) -> dict[str, object]:
    validated = validate_plan_file(plan, require_messages=False)
    commits: list[dict[str, object]] = []
    for commit in validated["commits"]:
        paths = [str(path) for path in commit.get("paths", [])]
        repo_path = str(commit.get("repo_path", validated["repo"]))
        item: dict[str, object] = {
            "id": str(commit.get("id", "")),
            "kind": str(commit.get("kind", "repo")),
            "scope_hint": str(commit.get("submodule_path") or commit.get("category") or commit.get("kind") or "repo"),
            "paths_count": len(paths),
            "paths_preview": paths[:24],
            "diff_summary": build_diff_summary(repo_path, paths),
            "type_hint": str(commit.get("type_hint", "")),
            "title_hint": str(commit.get("title_hint", "")),
            "bullet_hints": [str(hint) for hint in commit.get("bullet_hints", [])[:6]],
            "type": "",
            "title": "",
            "bullets": [],
        }
        if "unit_ids" in commit:
            item["unit_ids"] = list(commit["unit_ids"])
        commits.append(item)

    raw_units = validated.get("candidate_units")
    has_units = isinstance(raw_units, list) and len(raw_units) >= 2
    split_policy = str(
        validated.get("split_policy")
        or ("split" if validated.get("requested", {}).get("split_mode") == "split" and has_units else "single")
    )
    payload: dict[str, object] = {
        "schema_version": MESSAGE_SCHEMA_VERSION,
        "tool": "commit-skill",
        "mode": "message-only",
        "split_policy": split_policy,
        "repo": validated["repo"],
        "branch": validated.get("branch", ""),
        "rules": _template_rules(split_policy, has_units),
        "commits": commits,
    }
    if has_units:
        payload["candidate_units"] = _build_unit_templates(str(validated["repo"]), list(raw_units))
    return payload


def _validate_entry_dict(entry: object) -> dict[str, object]:
    if not isinstance(entry, dict):
        raise SkillError(ErrorCode.MESSAGE_FILE_INVALID, "提交消息条目必须为对象", {"entry": entry})
    extra_keys = sorted(set(entry) - ALLOWED_MESSAGE_KEYS)
    if extra_keys:
        raise SkillError(
            ErrorCode.MESSAGE_FILE_INVALID,
            "提交消息条目包含非法字段",
            {"entry": entry, "extra_keys": extra_keys},
        )
    minimal = {
        "id": entry.get("id", ""),
        "type": entry.get("type"),
        "title": entry.get("title"),
        "bullets": entry.get("bullets"),
    }
    if "unit_ids" in entry:
        minimal["unit_ids"] = entry["unit_ids"]
    validate_message_fields(minimal)
    return minimal


def _uses_custom_unit_grouping(entries: list[dict[str, object]], plan: dict[str, object]) -> bool:
    expected_ids = [str(commit.get("id", "")) for commit in plan.get("commits", [])]
    seen_ids = [entry.get("id") for entry in entries]
    if seen_ids == expected_ids and all(isinstance(cid, str) and cid for cid in seen_ids):
        for entry, planned in zip(entries, plan.get("commits", [])):
            if "unit_ids" in entry and entry["unit_ids"] != planned.get("unit_ids"):
                return True
        return False
    return any("unit_ids" in entry for entry in entries)


def _validate_unit_grouped_messages(
    entries: list[dict[str, object]],
    plan: dict[str, object],
) -> list[dict[str, object]]:
    planned_submodules = [
        commit for commit in plan.get("commits", []) if commit.get("kind") == "submodule_internal"
    ]
    sub_count = len(planned_submodules)
    if len(entries) < sub_count:
        raise SkillError(
            ErrorCode.MESSAGE_FILE_INVALID,
            "提交消息缺少必需的 submodule_internal 条目",
            {"expected_submodule_ids": [c["id"] for c in planned_submodules]},
        )
    merged_commits: list[dict[str, object]] = []
    for idx, planned in enumerate(planned_submodules):
        entry = entries[idx]
        expected_id = str(planned["id"])
        if entry.get("id") != expected_id or "unit_ids" in entry:
            raise SkillError(
                ErrorCode.MESSAGE_FILE_INVALID,
                "submodule_internal 提交必须保持原顺序与原 id，且不可使用 unit_ids",
                {"expected_id": expected_id, "seen": entry},
            )
        sub_commit = deepcopy(planned)
        sub_commit["type"] = entry["type"]
        sub_commit["title"] = entry["title"]
        sub_commit["bullets"] = entry["bullets"]
        merged_commits.append(sub_commit)

    root_entries = entries[sub_count:]
    merged_commits.extend(validate_and_expand_unit_commits(plan, root_entries))
    return merged_commits


def validate_message_file(data: dict[str, object], plan: dict[str, object]) -> dict[str, dict[str, object]]:
    if "repo" in data and data["repo"] != plan["repo"]:
        raise SkillError(
            ErrorCode.MESSAGE_FILE_INVALID,
            "提交消息 JSON 的 repo 与计划不一致",
            {"message_repo": data["repo"], "plan_repo": plan["repo"]},
        )

    commits = data.get("commits")
    if not isinstance(commits, list):
        raise SkillError(ErrorCode.MESSAGE_FILE_INVALID, "提交消息 JSON 缺少 commits 列表", {"messages_file": data})

    validated_entries = [_validate_entry_dict(entry) for entry in commits]
    if _uses_custom_unit_grouping(validated_entries, plan):
        expanded = _validate_unit_grouped_messages(validated_entries, plan)
        return {str(item["id"]): item for item in expanded}

    expected_ids = [str(commit.get("id", "")) for commit in plan.get("commits", [])]
    seen_ids: list[str] = []
    by_id: dict[str, dict[str, object]] = {}
    for entry in validated_entries:
        commit_id = entry.get("id")
        if not isinstance(commit_id, str) or not commit_id:
            raise SkillError(ErrorCode.MESSAGE_FILE_INVALID, "提交消息条目缺少 id", {"entry": entry})
        if commit_id in by_id:
            raise SkillError(ErrorCode.MESSAGE_FILE_INVALID, "提交消息条目 id 重复", {"id": commit_id})
        seen_ids.append(commit_id)
        by_id[commit_id] = entry

    missing_ids = [commit_id for commit_id in expected_ids if commit_id not in by_id]
    unexpected_ids = [commit_id for commit_id in by_id if commit_id not in set(expected_ids)]
    if seen_ids != expected_ids or missing_ids or unexpected_ids:
        raise SkillError(
            ErrorCode.MESSAGE_FILE_INVALID,
            "提交消息 JSON 与计划中的 commit 集合或顺序不一致",
            {
                "expected_ids": expected_ids,
                "seen_ids": seen_ids,
                "missing_ids": missing_ids,
                "unexpected_ids": unexpected_ids,
            },
        )
    return by_id


def merge_message_file(plan: dict[str, object], data: dict[str, object]) -> dict[str, object]:
    validated_plan = validate_plan_file(plan, require_messages=False)
    commits_raw = data.get("commits")
    if isinstance(commits_raw, list):
        if "repo" in data and data["repo"] != validated_plan["repo"]:
            raise SkillError(
                ErrorCode.MESSAGE_FILE_INVALID,
                "提交消息 JSON 的 repo 与计划不一致",
                {"message_repo": data["repo"], "plan_repo": validated_plan["repo"]},
            )
        parsed_entries = [_validate_entry_dict(entry) for entry in commits_raw]
        if _uses_custom_unit_grouping(parsed_entries, validated_plan):
            merged = deepcopy(validated_plan)
            merged["commits"] = _validate_unit_grouped_messages(parsed_entries, validated_plan)
            audited = apply_message_coverage(merged)
            return validate_plan_file(audited, require_messages=True)

    messages_by_id = validate_message_file(data, validated_plan)
    merged = deepcopy(validated_plan)
    for commit in merged["commits"]:
        payload = messages_by_id[str(commit["id"])]
        commit["type"] = payload["type"]
        commit["title"] = payload["title"]
        commit["bullets"] = payload["bullets"]
    audited = apply_message_coverage(merged)
    return validate_plan_file(audited, require_messages=True)
