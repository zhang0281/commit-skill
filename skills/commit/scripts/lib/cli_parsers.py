from __future__ import annotations

import argparse
from typing import Callable


def add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out")


def add_filter_and_mode_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--include", action="append", default=[])
    parser.add_argument("--exclude", action="append", default=[])
    parser.add_argument("--split-mode", choices=["auto", "single", "split"], default="auto")
    parser.add_argument("--sign-mode", choices=["auto", "signed", "unsigned"], default="auto")


def _register_session_and_plan_parsers(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    handlers: dict[str, Callable[[argparse.Namespace], int]],
) -> None:
    for name, help_text in (
        ("inventory", "Collect repo inventory"),
        ("prepare", "Build the immutable plan and AI message template in one invocation"),
    ):
        item = sub.add_parser(name, help=help_text)
        item.add_argument("--repo", required=True)
        add_filter_and_mode_flags(item)
        add_common_flags(item)
        item.set_defaults(func=handlers[name])

    doc = sub.add_parser("doctor", help="Show effective custom model configuration without exposing the API key")
    doc.add_argument("--probe", action="store_true", help="Send a minimal prompt and require the exact response ok")
    add_common_flags(doc)
    doc.set_defaults(func=handlers["doctor"])

    plan = sub.add_parser("plan", help="Build commit plan JSON")
    plan.add_argument("--repo", required=True)
    add_filter_and_mode_flags(plan)
    plan.add_argument("--summary-only", action="store_true")
    add_common_flags(plan)
    plan.set_defaults(func=handlers["plan"])

    fast = sub.add_parser("fast-commit", help="Prepare a fresh snapshot and apply an AI-generated message")
    fast.add_argument("--repo", required=True)
    fast.add_argument("--messages-file", required=True)
    fast.add_argument("--plan-file")
    add_filter_and_mode_flags(fast)
    add_common_flags(fast)
    fast.set_defaults(func=handlers["fast-commit"])

    sess = sub.add_parser("commit-session", help="Prepare snapshot, receive AI message JSON, and commit")
    sess.add_argument("--repo", required=True)
    sess.add_argument("--plan-file")
    add_filter_and_mode_flags(sess)
    sess.add_argument(
        "--require-custom-model",
        action="store_true",
        help="Require the configured OpenAI-compatible backend; never wait for host-AI stdin",
    )
    add_common_flags(sess)
    sess.set_defaults(func=handlers["commit-session"])


def _register_audit_and_apply_parsers(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    handlers: dict[str, Callable[[argparse.Namespace], int]],
) -> None:
    cov = sub.add_parser("coverage", help="Audit coverage by args or plan-file")
    cov.add_argument("--repo")
    cov.add_argument("--planned", action="append", default=[])
    cov.add_argument("--exclude", action="append", default=[])
    cov.add_argument("--plan-file")
    cov.add_argument("--messages-file")
    add_common_flags(cov)
    cov.set_defaults(func=handlers["coverage"])

    tmpl = sub.add_parser("message-template", help="Emit candidate commits for AI message generation")
    tmpl.add_argument("--plan-file", required=True)
    add_common_flags(tmpl)
    tmpl.set_defaults(func=handlers["message-template"])

    apply_p = sub.add_parser("apply-plan", help="Execute a finalized plan JSON")
    apply_p.add_argument("--plan-file", required=True)
    apply_p.add_argument("--messages-file")
    apply_p.add_argument("--repo")
    apply_p.add_argument("--sign-mode", choices=["auto", "signed", "unsigned"], default="auto")
    add_common_flags(apply_p)
    apply_p.set_defaults(func=handlers["apply-plan"])

    cmt = sub.add_parser("commit", help="Execute a single commit without a separate plan file")
    cmt.add_argument("--repo", required=True)
    cmt.add_argument("--file", action="append", required=True, default=[])
    cmt.add_argument(
        "--type",
        required=True,
        choices=["feat", "fix", "docs", "refactor", "test", "chore", "style", "perf"],
    )
    cmt.add_argument("--title", required=True)
    cmt.add_argument("--bullet", action="append", default=[])
    cmt.add_argument("--sign-mode", choices=["auto", "signed", "unsigned"], default="auto")
    cmt.add_argument("--dry-run", action="store_true")
    add_common_flags(cmt)
    cmt.set_defaults(func=handlers["commit"])


def build_cli_parser(handlers: dict[str, Callable[[argparse.Namespace], int]]) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Hybrid helper for the commit skill")
    sub = parser.add_subparsers(dest="command", required=True)
    _register_session_and_plan_parsers(sub, handlers)
    _register_audit_and_apply_parsers(sub, handlers)
    return parser
