from __future__ import annotations

from pathlib import Path
import re

from .errors import ErrorCode, SkillError
from .inventory import classify_path

MAX_CANDIDATE_UNITS = 8
COMPOUND_TEST_SUFFIXES = (".spec.ts", ".test.ts", ".spec.js", ".test.js", ".spec.tsx", ".test.tsx")
PACKAGE_ROOTS = {"skills", "packages", "apps", "services", "crates", "modules"}
SOURCE_ROOTS = {"src", "lib", "pkg", "internal", "cmd"}


def normalize_stem(path: str) -> str:
    name = Path(path.replace("\\", "/")).name.lower()
    for suffix in COMPOUND_TEST_SUFFIXES:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    else:
        if "." in name and not name.startswith("."):
            name = name.rsplit(".", 1)[0]
    if name.startswith("test_"):
        name = name[5:]
    for suffix in ("_test", "_spec", "_lib", "_tests"):
        if name.endswith(suffix) and len(name) > len(suffix):
            name = name[: -len(suffix)]
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "_", name).strip("_") or "root"


def _module_prefix(parts: list[str]) -> str:
    if len(parts) == 1:
        return "."
    head = parts[0]
    if head in PACKAGE_ROOTS and len(parts) >= 2:
        return f"{head}/{parts[1]}"
    if head in SOURCE_ROOTS and len(parts) >= 3:
        return f"{head}/{parts[1]}"
    return head


def _non_test_bucket_key(path: str, fine_code_stems: bool) -> tuple[str, str]:
    posix = path.replace("\\", "/")
    parts = posix.split("/")
    category = classify_path(posix)
    prefix = _module_prefix(parts)
    if category == "docs":
        if prefix.startswith(tuple(f"{root}/" for root in PACKAGE_ROOTS)):
            return (f"pkg:{prefix}", "docs")
        return ("root:docs" if prefix == "." else f"docs:{prefix}", "docs")
    if category == "config":
        if prefix.startswith(tuple(f"{root}/" for root in PACKAGE_ROOTS)):
            return (f"pkg:{prefix}", "config")
        return ("root:config" if prefix == "." else f"config:{prefix}", "config")
    stem = normalize_stem(posix)
    if fine_code_stems:
        return (f"code:{prefix}:{stem}", "code")
    return (f"code:{prefix}", "code")


def _cap_buckets(buckets: dict[str, dict[str, object]], limit: int = MAX_CANDIDATE_UNITS) -> list[dict[str, object]]:
    ordered = [buckets[key] for key in sorted(buckets)]
    while len(ordered) > limit:
        merged = False
        for idx in range(len(ordered) - 1, 0, -1):
            curr = ordered[idx]
            prev = ordered[idx - 1]
            if curr["is_pointer"] or prev["is_pointer"]:
                continue
            if curr["category"] == prev["category"]:
                prev["paths"] = sorted(dict.fromkeys(prev["paths"] + curr["paths"]))
                if curr["scope"] not in prev["scope"]:
                    prev["scope"] = f"{prev['scope']}+{curr['scope']}"[:48]
                ordered.pop(idx)
                merged = True
                break
        if not merged:
            curr = ordered.pop()
            target = ordered[-1]
            target["paths"] = sorted(dict.fromkeys(target["paths"] + curr["paths"]))
            target["category"] = "mixed"
    return ordered


def build_coupled_units(root_changed_files: list[str], pointer_paths: list[str]) -> list[dict[str, object]]:
    """Group root files into indivisible coupled units (binding tests to matching source stems)."""
    pointer_set = set(pointer_paths)
    code_files = [path for path in root_changed_files if classify_path(path) == "code"]
    distinct_code_stems = {normalize_stem(path) for path in code_files}
    fine_code_stems = len(distinct_code_stems) <= MAX_CANDIDATE_UNITS

    buckets: dict[str, dict[str, object]] = {}
    stem_to_bucket_key: dict[str, str] = {}
    test_files: list[str] = []

    for path in sorted(root_changed_files):
        if path in pointer_set:
            continue
        if classify_path(path) == "tests":
            test_files.append(path)
            continue
        key, category = _non_test_bucket_key(path, fine_code_stems)
        scope = key.split(":", 1)[-1]
        entry = buckets.setdefault(
            key,
            {"scope": scope, "category": category, "paths": [], "is_pointer": False},
        )
        entry["paths"].append(path)
        if entry["category"] != category:
            entry["category"] = "mixed"
        if category == "code":
            stem_to_bucket_key.setdefault(normalize_stem(path), key)

    for test_path in test_files:
        stem = normalize_stem(test_path)
        matched_key = stem_to_bucket_key.get(stem)
        if matched_key and matched_key in buckets:
            buckets[matched_key]["paths"].append(test_path)
            continue
        parts = test_path.replace("\\", "/").split("/")
        prefix = _module_prefix(parts)
        test_key = f"tests:{prefix}:{stem}" if fine_code_stems and len(test_files) <= 4 else f"tests:{prefix}"
        entry = buckets.setdefault(
            test_key,
            {"scope": test_key.split(":", 1)[-1], "category": "tests", "paths": [], "is_pointer": False},
        )
        entry["paths"].append(test_path)

    if pointer_paths:
        buckets["zz:submodule-pointers"] = {
            "scope": "submodule-pointers",
            "category": "submodule_pointer",
            "paths": sorted(dict.fromkeys(pointer_paths)),
            "is_pointer": True,
        }

    capped = _cap_buckets(buckets)
    units: list[dict[str, object]] = []
    for idx, item in enumerate(capped, start=1):
        units.append(
            {
                "unit_id": f"u{idx}",
                "scope": str(item["scope"]),
                "category": str(item["category"]),
                "paths": sorted(dict.fromkeys(str(path) for path in item["paths"])),
            }
        )
    return units


def count_functional_units(units: list[dict[str, object]]) -> int:
    functional = 0
    for unit in units:
        category = str(unit.get("category", ""))
        scope = str(unit.get("scope", ""))
        if category in {"code", "mixed", "tests"}:
            functional += 1
        elif any(scope.startswith(f"{root}/") for root in PACKAGE_ROOTS):
            functional += 1
    return functional


def should_expose_units(split_mode: str, units: list[dict[str, object]]) -> bool:
    if len(units) < 2 or split_mode == "single":
        return False
    if split_mode == "split":
        return True
    return count_functional_units(units) >= 2


def _verify_unit_partition(
    units_by_id: dict[str, dict[str, object]],
    root_entries: list[dict[str, object]],
) -> None:
    expected_unit_ids = list(units_by_id)
    seen_units: list[str] = []
    duplicates: list[str] = []
    unknown: list[str] = []
    for entry in root_entries:
        raw_ids = entry.get("unit_ids")
        if not isinstance(raw_ids, list) or not raw_ids or not all(isinstance(uid, str) and uid for uid in raw_ids):
            raise SkillError(
                ErrorCode.MESSAGE_FILE_INVALID,
                "使用 unit_ids 归并时，每个根仓提交条目必须提供非空字符串数组 unit_ids",
                {"entry": entry},
            )
        for uid in raw_ids:
            if uid not in units_by_id:
                unknown.append(uid)
            elif uid in seen_units:
                duplicates.append(uid)
            else:
                seen_units.append(uid)
    missing = [uid for uid in expected_unit_ids if uid not in set(seen_units)]
    if unknown or duplicates or missing:
        raise SkillError(
            ErrorCode.MESSAGE_FILE_INVALID,
            "commits[].unit_ids 必须对全部 candidate_units 构成不重不漏的划分",
            {
                "expected_unit_ids": expected_unit_ids,
                "unknown_unit_ids": sorted(set(unknown)),
                "duplicate_unit_ids": sorted(set(duplicates)),
                "missing_unit_ids": missing,
            },
        )


def validate_and_expand_unit_commits(
    plan: dict[str, object],
    root_entries: list[dict[str, object]],
) -> list[dict[str, object]]:
    units_list = plan.get("candidate_units")
    if not isinstance(units_list, list) or not units_list:
        raise SkillError(
            ErrorCode.MESSAGE_FILE_INVALID,
            "当前计划未启用 candidate_units，不能使用 unit_ids 拆分",
        )
    units_by_id = {str(unit["unit_id"]): unit for unit in units_list if isinstance(unit, dict) and unit.get("unit_id")}
    _verify_unit_partition(units_by_id, root_entries)

    sign_mode = str(plan.get("requested", {}).get("sign_mode", "auto"))
    default_hint = sign_mode
    if plan.get("commits"):
        default_hint = str(plan["commits"][-1].get("effective_sign_mode_hint", sign_mode))

    expanded: list[dict[str, object]] = []
    single_root = len(root_entries) == 1
    for entry in root_entries:
        unit_ids = [str(uid) for uid in entry["unit_ids"]]
        paths = sorted(dict.fromkeys(path for uid in unit_ids for path in units_by_id[uid]["paths"]))
        categories = {str(units_by_id[uid]["category"]) for uid in unit_ids}
        category = next(iter(categories)) if len(categories) == 1 else "mixed"
        if single_root and category == "submodule_pointer":
            commit_id = "repo:submodule-pointers"
        elif single_root:
            commit_id = "repo:single"
        else:
            commit_id = str(entry.get("id") or f"repo:{'+'.join(unit_ids)}")
        expanded.append(
            {
                "id": commit_id,
                "kind": "repo",
                "repo_path": str(plan["repo"]),
                "paths": paths,
                "unit_ids": unit_ids,
                "category": category,
                "type": entry["type"],
                "title": entry["title"],
                "bullets": entry["bullets"],
                "sign_mode": sign_mode,
                "effective_sign_mode_hint": default_hint,
            }
        )
    return expanded
