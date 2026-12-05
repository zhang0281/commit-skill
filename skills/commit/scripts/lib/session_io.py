from __future__ import annotations

import codecs
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from .errors import ErrorCode, SkillError
from .messages import merge_message_file
from .model_backend import generate_messages


FAST_MESSAGES_FILE_PATTERN = re.compile(r"commit-messages-[A-Za-z0-9_-]{6,}\.json\Z")
FAST_MESSAGES_DIR = Path("/tmp")
MODEL_RETRY_COUNT = 2
STDIN_CHUNK_SIZE = 4096


def atomic_write_text(path: str, content: str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, target)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def maybe_write_output(payload: dict[str, object], out_path: str | None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if out_path:
        atomic_write_text(out_path, text + "\n")
    print(text)


def write_json_file(payload: dict[str, object], out_path: str | None) -> None:
    if not out_path:
        return
    atomic_write_text(out_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def write_session_payload(payload: dict[str, object], out_path: str | None = None) -> None:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if out_path:
        atomic_write_text(out_path, text + "\n")
    print(text, flush=True)


def default_plan_file(repo: str) -> str:
    repo_hash = hashlib.sha256(repo.encode("utf-8", "surrogateescape")).hexdigest()[:12]
    return str(Path(tempfile.gettempdir(), f"commit-plan-{repo_hash}.json"))


def allocate_temp_json(prefix: str) -> str:
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".json", dir=str(FAST_MESSAGES_DIR))
    os.close(fd)
    return path


def default_session_plan_file(repo: str) -> str:
    repo_hash = hashlib.sha256(repo.encode("utf-8", "surrogateescape")).hexdigest()[:12]
    return allocate_temp_json(f"commit-plan-{repo_hash}-")


def validate_fast_messages_file(path: str) -> None:
    message_path = Path(path)
    if message_path.parent != FAST_MESSAGES_DIR or not FAST_MESSAGES_FILE_PATTERN.fullmatch(message_path.name):
        raise SkillError(
            ErrorCode.INVALID_ARGUMENT,
            "fast-commit 的 --messages-file 必须位于 /tmp 且包含随机后缀",
            {"messages_file": path, "expected": "/tmp/commit-messages-<random>.json"},
        )


def canonical_value(path: str) -> str:
    return os.path.realpath(os.path.abspath(path))


@contextmanager
def muted_stdin_echo():
    try:
        if not sys.stdin.isatty():
            yield
            return
        import termios

        fd = sys.stdin.fileno()
        attributes = termios.tcgetattr(fd)
        muted = attributes.copy()
        muted[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSADRAIN, muted)
    except (ImportError, OSError, io.UnsupportedOperation):
        yield
        return
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, attributes)


def _try_parse_json_buffer(buffer: str) -> tuple[dict[str, object] | None, json.JSONDecodeError | None]:
    stripped = buffer.strip()
    if not stripped:
        return None, None
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError as exc:
        return None, exc
    if not isinstance(payload, dict):
        raise SkillError(ErrorCode.MESSAGE_FILE_INVALID, "session messages JSON 顶层必须为对象")
    return payload, None


def _read_from_fd(fd: int) -> dict[str, object]:
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    chunks: list[str] = []
    last_error: json.JSONDecodeError | None = None
    while True:
        raw = os.read(fd, STDIN_CHUNK_SIZE)
        if not raw:
            tail = decoder.decode(b"", final=True)
            if tail:
                chunks.append(tail)
            parsed, last_error = _try_parse_json_buffer("".join(chunks))
            if parsed is not None:
                return parsed
            break
        chunks.append(decoder.decode(raw, final=False))
        parsed, last_error = _try_parse_json_buffer("".join(chunks))
        if parsed is not None:
            return parsed
    if last_error is not None:
        raise SkillError(ErrorCode.MESSAGE_FILE_INVALID, f"session messages JSON 解析失败: {last_error}") from last_error
    raise SkillError(ErrorCode.MESSAGE_FILE_INVALID, "commit-session 未收到 messages JSON")


def read_session_messages() -> dict[str, object]:
    """Read one JSON object from stdin without blocking on missing trailing newlines."""
    with muted_stdin_echo():
        try:
            fd = sys.stdin.fileno()
        except (AttributeError, OSError, io.UnsupportedOperation):
            fd = None
        if fd is not None:
            return _read_from_fd(fd)
        chunks: list[str] = []
        last_error: json.JSONDecodeError | None = None
        for line in sys.stdin:
            chunks.append(line)
            parsed, last_error = _try_parse_json_buffer("".join(chunks))
            if parsed is not None:
                return parsed
        if last_error is not None:
            raise SkillError(ErrorCode.MESSAGE_FILE_INVALID, f"session messages JSON 解析失败: {last_error}") from last_error
        raise SkillError(ErrorCode.MESSAGE_FILE_INVALID, "commit-session 未收到 messages JSON")


def merge_session_messages(
    plan: dict[str, object],
    message_payload: dict[str, object],
    custom_model: bool,
) -> dict[str, object]:
    try:
        return merge_message_file(plan, message_payload)
    except SkillError as exc:
        if custom_model and exc.code in {ErrorCode.PLAN_FILE_INVALID, ErrorCode.MESSAGE_FILE_INVALID}:
            raise SkillError(
                ErrorCode.MODEL_REQUEST_FAILED,
                "自定义模型返回的 message JSON 未通过 schema 校验",
                {"reason": exc.message},
            ) from exc
        raise


def generate_custom_plan_with_retry(
    plan: dict[str, object],
    config,
    message_template: dict[str, object],
    retry_count: int = MODEL_RETRY_COUNT,
    generator=generate_messages,
) -> tuple[dict[str, object] | None, dict[str, object] | None, list[SkillError]]:
    """Try custom message generation, including schema merge, before host fallback."""
    failures: list[SkillError] = []
    for _ in range(retry_count + 1):
        try:
            message_payload = generator(config, message_template)
            merged_plan = merge_session_messages(plan, message_payload, custom_model=True)
            return merged_plan, message_payload, failures
        except SkillError as exc:
            if exc.code != ErrorCode.MODEL_REQUEST_FAILED:
                raise
            failures.append(exc)
    return None, None, failures


def model_fallback_payload(failures: list[SkillError]) -> dict[str, object]:
    last_failure = failures[-1]
    return {
        "phase": "fallback",
        "ok": True,
        "error_code": ErrorCode.OK.name,
        "exit_code": int(ErrorCode.OK),
        "message_source": "stdin",
        "fallback_from": "custom-model",
        "fallback_to": "stdin",
        "model_attempts": len(failures),
        "retry_count": max(0, len(failures) - 1),
        "model_error_code": last_failure.name,
        "message": "自定义模型连续失败，现交回宿主 AI 生成 message JSON",
    }


def model_failure_after_retries(failures: list[SkillError]) -> SkillError:
    last_failure = failures[-1]
    return SkillError(
        ErrorCode.MODEL_REQUEST_FAILED,
        "自定义模型连续失败，已达到重试上限；require-custom-model 禁止回退",
        {
            "attempts": len(failures),
            "retry_count": max(0, len(failures) - 1),
            "fallback": "disabled",
            "last_error_code": last_failure.name,
        },
    )
