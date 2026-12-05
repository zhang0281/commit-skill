from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

from .errors import ErrorCode, SkillError
from .models import CmdResult


GIT = "git"
GPG = "gpg"
GPGCONF = "gpgconf"
DEFAULT_SEMANTIC_DIFF_LIMIT = 24000
UNTRACKED_FILE_READ_LIMIT = 4096
DIFF_SPLIT_RE = re.compile(r"(?m)^(?=diff --git )")
HUNK_CONTEXT_RE = re.compile(r"^@@ [^@\n]+ @@(?:\s*(.+))?$")
DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")


def run_cmd(args: list[str], cwd: str | None = None, env: dict[str, str] | None = None) -> CmdResult:
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            env=env,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
        )
    except FileNotFoundError as exc:
        return CmdResult(args=args, returncode=127, stdout="", stderr=str(exc))
    return CmdResult(args=args, returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def git(repo: str, *extra: str, env: dict[str, str] | None = None) -> CmdResult:
    return run_cmd([GIT, "-C", repo, *extra], env=env)


def gpg(*extra: str, env: dict[str, str] | None = None) -> CmdResult:
    return run_cmd([GPG, *extra], env=env)


def gpgconf(*extra: str, env: dict[str, str] | None = None) -> CmdResult:
    return run_cmd([GPGCONF, *extra], env=env)


def repo_root(repo: str) -> str:
    result = git(repo, "rev-parse", "--show-toplevel")
    if result.returncode != 0:
        raise SkillError(ErrorCode.NOT_GIT_REPO, result.stderr.strip() or "无法识别 Git 仓库", {"repo": repo})
    return result.stdout.strip()


def head_exists(repo: str) -> bool:
    return git(repo, "rev-parse", "--verify", "HEAD").returncode == 0


def diff_stat_lines(repo: str, paths: list[str]) -> list[str]:
    if not paths:
        return []
    has_head = head_exists(repo)
    target = "HEAD" if has_head else "--cached"
    result = git(repo, "diff", "--stat=120", target, "--", *paths)
    if result.returncode != 0 or not result.stdout.strip():
        if has_head:
            result = git(repo, "diff", "--stat=120", "--cached", "--", *paths)
        if result.returncode != 0 or not result.stdout.strip():
            return [f" {path} (new file)" for path in paths[:30]]
    lines = [line for line in result.stdout.splitlines() if line.strip() and "|" in line]
    return lines[:30]


def diff_name_status(repo: str, paths: list[str]) -> list[dict[str, str]]:
    if not paths:
        return []
    has_head = head_exists(repo)
    target = "HEAD" if has_head else "--cached"
    result = git(repo, "diff", "--name-status", target, "--", *paths)
    if result.returncode != 0 or not result.stdout.strip():
        if has_head:
            result = git(repo, "diff", "--name-status", "--cached", "--", *paths)
        if result.returncode != 0 or not result.stdout.strip():
            return [{"status": "A", "path": path} for path in paths[:50]]
    entries: list[dict[str, str]] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) >= 3 and parts[0].startswith(("R", "C")):
            entries.append({"status": parts[0].strip(), "old_path": parts[1].strip(), "path": parts[2].strip()})
        elif len(parts) >= 2:
            entries.append({"status": parts[0].strip(), "path": parts[1].strip()})
    return entries[:50]


def _untracked_chunk(repo: str, relative: str) -> tuple[str, str] | None:
    path = Path(repo, relative)
    if not os.path.lexists(path):
        return None
    if path.is_symlink():
        try:
            target = os.readlink(path)
        except OSError:
            return None
        return f"\n--- untracked symlink: {relative} -> {target} ---\n", f"{relative} (symlink -> {target})"
    if path.is_file():
        try:
            with path.open("rb") as handle:
                data = handle.read(UNTRACKED_FILE_READ_LIMIT)
        except OSError:
            return None
        if b"\0" in data:
            return f"\n--- untracked binary: {relative} ---\n", f"{relative} (new binary)"
        text = data.decode("utf-8", "replace")
        return f"\n--- untracked file: {relative} ---\n{text}", f"{relative} (new file)"
    kind = "directory" if path.is_dir() else "special"
    return f"\n--- untracked {kind}: {relative} ---\n", f"{relative} (new {kind})"


def _extract_section_outline(section: str) -> str | None:
    lines = section.splitlines()
    if not lines:
        return None
    header = DIFF_HEADER_RE.match(lines[0])
    label = header.group(2) if header else lines[0]
    contexts: list[str] = []
    for line in lines[1:]:
        match = HUNK_CONTEXT_RE.match(line)
        if not match or not match.group(1):
            continue
        ctx = match.group(1).strip()
        if ctx and ctx not in contexts:
            contexts.append(ctx[:80])
        if len(contexts) >= 4:
            break
    return f"{label}: {', '.join(contexts)}" if contexts else label


def _collect_diff_chunks(repo: str, paths: list[str]) -> tuple[list[str], list[str]]:
    target = "HEAD" if head_exists(repo) else "--cached"
    result = git(repo, "diff", "--no-ext-diff", "--no-color", "--unified=3", target, "--", *paths)
    chunks: list[str] = []
    outline: list[str] = []
    if result.returncode == 0 and result.stdout:
        for section in DIFF_SPLIT_RE.split(result.stdout):
            if not section:
                continue
            chunks.append(section)
            summary = _extract_section_outline(section)
            if summary:
                outline.append(summary)

    untracked = git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--", *paths)
    if untracked.returncode == 0:
        for relative in untracked.stdout.split("\0"):
            if not relative:
                continue
            built = _untracked_chunk(repo, relative)
            if built is not None:
                chunks.append(built[0])
                outline.append(built[1])
    return chunks, outline


def _allocate_fair_quotas(lengths: list[int], budget: int) -> list[int]:
    count = len(lengths)
    if count == 0 or budget <= 0:
        return [0] * count
    quotas = [0] * count
    remaining = budget
    active = sorted(range(count), key=lambda idx: lengths[idx])
    for pos, idx in enumerate(active):
        share = remaining // (count - pos)
        if lengths[idx] <= share:
            quotas[idx] = lengths[idx]
            remaining -= lengths[idx]
        else:
            for rest_idx in active[pos:]:
                quotas[rest_idx] = share
            break
    return quotas


def _truncate_chunks_fairly(chunks: list[str], outline: list[str], limit: int) -> str:
    header = ""
    if outline:
        preview = "\n".join(f"  - {item}" for item in outline[:60])
        header = f"--- diff outline ({len(outline)} files) ---\n{preview}\n"
    header_bytes = len(header.encode("utf-8", "replace"))
    if header_bytes >= limit // 2:
        header = header.encode("utf-8", "replace")[: limit // 3].decode("utf-8", "ignore") + "\n"
        header_bytes = len(header.encode("utf-8", "replace"))

    encoded_chunks = [chunk.encode("utf-8", "replace") for chunk in chunks]
    marker = b"\n... [file diff truncated]\n"
    usable_budget = max(0, limit - header_bytes - len(b"\n... [semantic diff truncated]"))
    quotas = _allocate_fair_quotas([len(item) for item in encoded_chunks], usable_budget)

    rendered: list[str] = [header] if header else []
    for raw_bytes, quota in zip(encoded_chunks, quotas):
        if len(raw_bytes) <= quota:
            rendered.append(raw_bytes.decode("utf-8", "ignore"))
        elif quota > len(marker) + 32:
            sliced = raw_bytes[: quota - len(marker)].decode("utf-8", "ignore")
            rendered.append(sliced + marker.decode("utf-8"))
        elif quota > 0:
            rendered.append(raw_bytes[:quota].decode("utf-8", "ignore"))
    rendered.append("\n... [semantic diff truncated]")
    return "".join(rendered)


def diff_outline_lines(repo: str, paths: list[str]) -> list[str]:
    if not paths:
        return []
    _, outline = _collect_diff_chunks(repo, paths)
    return outline[:60]


def semantic_diff_excerpt(
    repo: str,
    paths: list[str],
    limit: int = DEFAULT_SEMANTIC_DIFF_LIMIT,
) -> dict[str, object]:
    """Return a bounded patch plus safe untracked excerpts with fair per-file quotas."""
    if not paths:
        return {"text": "", "truncated": False, "bytes": 0}
    chunks, outline = _collect_diff_chunks(repo, paths)
    combined = "".join(chunks)
    encoded = combined.encode("utf-8", "replace")
    truncated = len(encoded) > limit
    if truncated:
        combined = _truncate_chunks_fairly(chunks, outline, limit)
    return {"text": combined, "truncated": truncated, "bytes": len(encoded)}


def git_get(repo: str, key: str, global_scope: bool = False) -> str:
    args = ["config"]
    if global_scope:
        args.append("--global")
    args.extend(["--get", key])
    result = git(repo, *args)
    return result.stdout.strip() if result.returncode == 0 else ""
