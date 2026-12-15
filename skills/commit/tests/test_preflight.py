from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "scripts"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.errors import ErrorCode, SkillError
from lib.preflight import finish_preflight, start_preflight


class PreflightTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.repo = Path(self.tempdir.name)
        subprocess.run(["git", "init", "-b", "main", str(self.repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "commit.gpgsign", "false"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True)
        (self.repo / "a.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "a.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "init"], check=True, capture_output=True)

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def plan(self, paths: list[str] | None = None) -> dict[str, object]:
        paths = ["a.txt"] if paths is None else paths
        return {
            "repo": str(self.repo),
            "coverage_baseline": {
                "root_changed_files": paths,
                "required_pointer_updates": [],
                "submodule_changes": [],
            },
            "commits": [{"repo_path": str(self.repo), "paths": paths}],
        }

    def check_staged_deletion(self, regenerate: bool) -> None:
        (self.repo / "a.txt").unlink()
        subprocess.run(["git", "-C", str(self.repo), "add", "a.txt"], check=True)
        (self.repo / ".gitignore").write_text("a.txt\n", encoding="utf-8")
        if regenerate:
            (self.repo / "a.txt").write_text("regenerated  \n", encoding="utf-8")
        before = (self.repo / ".git" / "index").read_bytes()
        payload = finish_preflight(start_preflight(self.plan([".gitignore", "a.txt"])))
        self.assertTrue(payload["passed"])
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), before)
        cached = subprocess.run(["git", "-C", str(self.repo), "diff", "--cached", "--name-status"], capture_output=True, text=True, check=True)
        self.assertEqual(cached.stdout, "D\ta.txt\n")
        if regenerate:
            self.assertEqual((self.repo / "a.txt").read_text(), "regenerated  \n")

    def test_preserves_staged_deletion_of_regenerated_ignored_file(self) -> None:
        self.check_staged_deletion(regenerate=True)

    def test_handles_already_staged_missing_file(self) -> None:
        self.check_staged_deletion(regenerate=False)

    def test_handles_unstaged_missing_file(self) -> None:
        (self.repo / "a.txt").unlink()
        payload = finish_preflight(start_preflight(self.plan()))
        self.assertTrue(payload["passed"])
        cached = subprocess.run(["git", "-C", str(self.repo), "diff", "--cached", "--name-only"], capture_output=True, text=True, check=True)
        self.assertEqual(cached.stdout, "")

    def test_checks_tracked_file_even_when_ignore_rule_matches(self) -> None:
        (self.repo / ".gitignore").write_text("a.txt\n", encoding="utf-8")
        (self.repo / "a.txt").write_text("bad trailing space  \n", encoding="utf-8")
        with self.assertRaises(SkillError) as ctx:
            start_preflight(self.plan())
        self.assertEqual(ctx.exception.code, ErrorCode.PREFLIGHT_FAILED)

    def test_stages_tracked_files_inside_ignored_directories(self) -> None:
        paths = [".code-abyss/index.db", "src/__pycache__/module.pyc"]
        for path in paths:
            file = self.repo / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"old\x00cache")
        subprocess.run(["git", "-C", str(self.repo), "add", "--", *paths], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "track caches"], check=True, capture_output=True)
        (self.repo / ".gitignore").write_text("/.code-abyss/\n__pycache__/\n", encoding="utf-8")
        for path in paths:
            (self.repo / path).write_bytes(b"updated\x00cache")
        before = (self.repo / ".git" / "index").read_bytes()
        payload = finish_preflight(start_preflight(self.plan([".gitignore", *paths])))
        self.assertTrue(payload["passed"])
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), before)

    def test_checks_whitespace_inside_ignored_directory(self) -> None:
        directory = self.repo / "cache"
        directory.mkdir()
        (directory / "tracked.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "cache/tracked.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "track cache"], check=True, capture_output=True)
        (self.repo / ".gitignore").write_text("cache/\n", encoding="utf-8")
        (directory / "tracked.txt").write_text("bad trailing space  \n", encoding="utf-8")
        before = (self.repo / ".git" / "index").read_bytes()
        with self.assertRaises(SkillError) as ctx:
            start_preflight(self.plan(["cache/tracked.txt"]))
        self.assertEqual(ctx.exception.code, ErrorCode.PREFLIGHT_FAILED)
        self.assertIn("diff_check", ctx.exception.details)
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), before)

    def test_rejects_untracked_file_inside_ignored_directory(self) -> None:
        (self.repo / "cache").mkdir()
        (self.repo / "cache/new.pyc").write_bytes(b"new cache")
        (self.repo / ".gitignore").write_text("cache/\n", encoding="utf-8")
        with self.assertRaises(SkillError) as ctx:
            start_preflight(self.plan(["cache/new.pyc"]))
        self.assertEqual(ctx.exception.code, ErrorCode.PREFLIGHT_FAILED)
        self.assertEqual(ctx.exception.details["staging_phase"], "add_existing")

    def test_rejects_ignored_file_without_staged_deletion(self) -> None:
        (self.repo / ".gitignore").write_text("cache.pyc\n", encoding="utf-8")
        (self.repo / "cache.pyc").write_bytes(b"cache")
        with self.assertRaises(SkillError) as ctx:
            start_preflight(self.plan(["cache.pyc"]))
        self.assertEqual(ctx.exception.code, ErrorCode.PREFLIGHT_FAILED)
        self.assertEqual(ctx.exception.details["staging_phase"], "add_existing")

    def test_runs_configured_command_and_diff_check_without_touching_index(self) -> None:
        (self.repo / "a.txt").write_text("changed\n", encoding="utf-8")
        (self.repo / ".commit-skill.json").write_text(
            json.dumps({"preflight": {"commands": [{"name": "ok", "argv": ["python3", "-c", "print('ok')"]}]}}),
            encoding="utf-8",
        )
        run = start_preflight(self.plan())
        payload = finish_preflight(run)
        self.assertTrue(payload["passed"])
        self.assertEqual(payload["tests"][0]["stdout"].strip(), "ok")
        cached = subprocess.run(["git", "-C", str(self.repo), "diff", "--cached", "--name-only"], capture_output=True, text=True, check=True)
        self.assertEqual(cached.stdout, "")

    def test_rejects_whitespace_error(self) -> None:
        (self.repo / "a.txt").write_text("bad trailing space  \n", encoding="utf-8")
        with self.assertRaises(SkillError) as ctx:
            start_preflight(self.plan())
        self.assertEqual(ctx.exception.code, ErrorCode.PREFLIGHT_FAILED)

    def test_rejects_malformed_preflight_config(self) -> None:
        (self.repo / "a.txt").write_text("changed\n", encoding="utf-8")
        (self.repo / ".commit-skill.json").write_text(json.dumps({"preflight": []}), encoding="utf-8")
        with self.assertRaises(SkillError) as ctx:
            start_preflight(self.plan())
        self.assertEqual(ctx.exception.code, ErrorCode.PREFLIGHT_FAILED)

    def test_diff_check_isolates_objects_and_succeeds_with_readonly_git_dir(self) -> None:
        (self.repo / "a.txt").write_text("updated\n", encoding="utf-8")
        (self.repo / "b.txt").write_text("brand new\n", encoding="utf-8")
        git_dir = self.repo / ".git"
        objects_dir = git_dir / "objects"
        before_objects = sorted(str(p.relative_to(objects_dir)) for p in objects_dir.rglob("*"))

        os.chmod(objects_dir, 0o555)
        os.chmod(git_dir, 0o555)
        try:
            payload = finish_preflight(start_preflight(self.plan(["a.txt", "b.txt"])))
            self.assertTrue(payload["passed"])
        finally:
            os.chmod(git_dir, 0o755)
            os.chmod(objects_dir, 0o755)

        after_objects = sorted(str(p.relative_to(objects_dir)) for p in objects_dir.rglob("*"))
        self.assertEqual(after_objects, before_objects)

    def test_diff_check_isolates_submodule_objects_when_readonly(self) -> None:
        child_src = Path(self.tempdir.name) / "child_src"
        child_src.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(child_src)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(child_src), "config", "commit.gpgsign", "false"], check=True)
        subprocess.run(["git", "-C", str(child_src), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(child_src), "config", "user.name", "Test"], check=True)
        (child_src / "mod.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(child_src), "add", "mod.py"], check=True)
        subprocess.run(["git", "-C", str(child_src), "commit", "-m", "init child"], check=True, capture_output=True)

        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "protocol.file.allow=always", "submodule", "add", str(child_src), "vendor/child"],
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "add submodule"], check=True, capture_output=True)

        sub_repo = self.repo / "vendor/child"
        (sub_repo / "mod.py").write_text("x = 2\n", encoding="utf-8")
        (sub_repo / "new_mod.py").write_text("y = 3\n", encoding="utf-8")
        sub_git_dir = Path(
            subprocess.run(["git", "-C", str(sub_repo), "rev-parse", "--git-dir"], capture_output=True, text=True, check=True).stdout.strip()
        )
        if not sub_git_dir.is_absolute():
            sub_git_dir = (sub_repo / sub_git_dir).resolve()
        sub_objects_dir = sub_git_dir / "objects"
        before_objects = sorted(str(p.relative_to(sub_objects_dir)) for p in sub_objects_dir.rglob("*"))

        os.chmod(sub_objects_dir, 0o555)
        os.chmod(sub_git_dir, 0o555)
        try:
            plan = {
                "repo": str(self.repo),
                "coverage_baseline": {
                    "root_changed_files": [],
                    "required_pointer_updates": ["vendor/child"],
                    "submodule_changes": [
                        {
                            "path": "vendor/child",
                            "repo_path": str(sub_repo),
                            "changed_files": ["mod.py", "new_mod.py"],
                        }
                    ],
                },
                "commits": [{"repo_path": str(sub_repo), "paths": ["mod.py", "new_mod.py"]}],
            }
            payload = finish_preflight(start_preflight(plan))
            self.assertTrue(payload["passed"])
        finally:
            os.chmod(sub_git_dir, 0o755)
            os.chmod(sub_objects_dir, 0o755)

        after_objects = sorted(str(p.relative_to(sub_objects_dir)) for p in sub_objects_dir.rglob("*"))
        self.assertEqual(after_objects, before_objects)
