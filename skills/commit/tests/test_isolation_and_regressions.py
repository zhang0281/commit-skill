from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "scripts"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.inventory import fingerprint_paths
from lib.preflight import finish_preflight, start_preflight
from lib.process import semantic_diff_excerpt

SCRIPT = ROOT / "commit_skill.py"


def clean_env() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if not name.startswith(("commit_", "COMMIT_"))}


def init_git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "commit.gpgsign", "false"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)


class IsolationAndRegressionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.repo = Path(self.tempdir.name) / "repo"
        self.repo.mkdir()
        init_git_repo(self.repo)
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "base.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "init"], check=True, capture_output=True)

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_excluded_prestaged_file_is_not_committed_and_stays_staged(self) -> None:
        (self.repo / "secret.env").write_text("TOKEN=secret\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "secret.env"], check=True)
        (self.repo / "app.py").write_text("print('safe')\n", encoding="utf-8")

        msg = json.dumps({"commits": [{"id": "repo:single", "type": "feat", "title": "新增应用入口", "bullets": ["添加 app.py"]}]})
        result = subprocess.run(
            ["python3", "-B", str(SCRIPT), "commit-session", "--repo", str(self.repo), "--exclude", "secret.env", "--sign-mode", "unsigned", "--json"],
            input=msg,
            capture_output=True,
            text=True,
            env=clean_env(),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        complete = json.loads(result.stdout.splitlines()[-1])
        self.assertTrue(complete["ok"])
        self.assertTrue(complete["plan_file_removed"])
        self.assertFalse(Path(complete["plan_file"]).exists())

        committed = subprocess.run(
            ["git", "-C", str(self.repo), "show", "--name-only", "--format=", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        self.assertEqual(committed, ["app.py"])

        staged = subprocess.run(
            ["git", "-C", str(self.repo), "diff", "--cached", "--name-only"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        self.assertEqual(staged, ["secret.env"])

    def test_multi_commit_apply_plan_succeeds_when_all_files_prestaged(self) -> None:
        (self.repo / "a.py").write_text("a = 1\n", encoding="utf-8")
        (self.repo / "b.py").write_text("b = 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "a.py", "b.py"], check=True)

        plan_file = Path(self.tempdir.name) / "multi.plan.json"
        plan_file.write_text(
            json.dumps(
                {
                    "repo": str(self.repo),
                    "requested": {"sign_mode": "unsigned"},
                    "coverage_baseline": {
                        "root_changed_files": ["a.py", "b.py"],
                        "root_fingerprints": fingerprint_paths(str(self.repo), ["a.py", "b.py"]),
                        "explicit_excluded_files": [],
                        "submodule_changes": [],
                        "required_pointer_updates": [],
                    },
                    "exclude": [],
                    "commits": [
                        {"id": "c1", "repo_path": str(self.repo), "paths": ["a.py"], "type": "feat", "title": "新增 a", "bullets": ["添加 a.py"], "sign_mode": "unsigned"},
                        {"id": "c2", "repo_path": str(self.repo), "paths": ["b.py"], "type": "feat", "title": "新增 b", "bullets": ["添加 b.py"], "sign_mode": "unsigned"},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        result = subprocess.run(
            ["python3", "-B", str(SCRIPT), "apply-plan", "--plan-file", str(plan_file), "--repo", str(self.repo), "--sign-mode", "unsigned", "--json"],
            capture_output=True,
            text=True,
            env=clean_env(),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        c1_files = subprocess.run(["git", "-C", str(self.repo), "show", "--name-only", "--format=", "HEAD~1"], capture_output=True, text=True, check=True).stdout.splitlines()
        c2_files = subprocess.run(["git", "-C", str(self.repo), "show", "--name-only", "--format=", "HEAD"], capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertEqual(c1_files, ["a.py"])
        self.assertEqual(c2_files, ["b.py"])

    def test_staged_git_mv_rename_commits_cleanly_while_preserving_excluded_staged_file(self) -> None:
        subprocess.run(["git", "-C", str(self.repo), "mv", "base.txt", "renamed.txt"], check=True)
        (self.repo / "excluded.txt").write_text("keep staged\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "excluded.txt"], check=True)

        msg = json.dumps({"commits": [{"id": "repo:single", "type": "refactor", "title": "重命名基础文件", "bullets": ["将 base.txt 重命名为 renamed.txt"]}]})
        result = subprocess.run(
            ["python3", "-B", str(SCRIPT), "commit-session", "--repo", str(self.repo), "--exclude", "excluded.txt", "--sign-mode", "unsigned", "--json"],
            input=msg,
            capture_output=True,
            text=True,
            env=clean_env(),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        show = subprocess.run(["git", "-C", str(self.repo), "show", "--name-status", "-M", "--format=", "HEAD"], capture_output=True, text=True, check=True).stdout
        self.assertIn("R100\tbase.txt\trenamed.txt", show)
        self.assertNotIn("excluded.txt", show)
        staged = subprocess.run(["git", "-C", str(self.repo), "diff", "--cached", "--name-only"], capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertEqual(staged, ["excluded.txt"])

    def test_submodule_chinese_and_space_paths_and_partial_postflight(self) -> None:
        child = Path(self.tempdir.name) / "child"
        child.mkdir()
        init_git_repo(child)
        (child / "说明文档.md").write_text("v1\n", encoding="utf-8")
        (child / "my file.txt").write_text("v1\n", encoding="utf-8")
        (child / "extra.txt").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(child), "add", "."], check=True)
        subprocess.run(["git", "-C", str(child), "commit", "-m", "init child"], check=True, capture_output=True)

        subprocess.run(["git", "-C", str(self.repo), "-c", "protocol.file.allow=always", "submodule", "add", str(child), "vendor/child"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "add sub"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo / "vendor/child"), "config", "commit.gpgsign", "false"], check=True)
        subprocess.run(["git", "-C", str(self.repo / "vendor/child"), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.repo / "vendor/child"), "config", "user.name", "Test"], check=True)

        # Put a failing .commit-skill.json inside the submodule to verify trust boundary ignores it
        (self.repo / "vendor/child/.commit-skill.json").write_text(
            json.dumps({"preflight": {"commands": [{"name": "must-not-run", "argv": ["python3", "-c", "raise SystemExit(9)"]}]}}),
            encoding="utf-8",
        )
        (self.repo / "vendor/child/说明文档.md").write_text("v2\n", encoding="utf-8")
        (self.repo / "vendor/child/my file.txt").write_text("v2\n", encoding="utf-8")
        (self.repo / "vendor/child/extra.txt").write_text("uncommitted\n", encoding="utf-8")

        msg = json.dumps(
            {
                "commits": [
                    {"id": "submodule-internal:vendor/child", "type": "docs", "title": "更新子模块中文与空格路径文件", "bullets": ["更新说明文档与空格路径文件"]},
                    {"id": "repo:submodule-pointers", "type": "chore", "title": "同步子模块指针", "bullets": ["记录 vendor/child 最新提交"]},
                ]
            }
        )
        result = subprocess.run(
            [
                "python3",
                "-B",
                str(SCRIPT),
                "commit-session",
                "--repo",
                str(self.repo),
                "--include",
                "vendor/child/说明文档.md",
                "--include",
                "vendor/child/my file.txt",
                "--sign-mode",
                "unsigned",
                "--json",
            ],
            input=msg,
            capture_output=True,
            text=True,
            env=clean_env(),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        complete = json.loads(result.stdout.splitlines()[-1])
        self.assertTrue(complete["ok"])
        self.assertFalse(complete["preflight"]["tests_configured"])
        self.assertTrue(complete["postflight"]["snapshot_clean"])
        self.assertEqual(complete["postflight"]["post_snapshot_changes"], [])

    def test_leading_space_filename_and_root_only_include_with_submodule(self) -> None:
        child = Path(self.tempdir.name) / "sub2"
        child.mkdir()
        init_git_repo(child)
        (child / "base.txt").write_text("c1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(child), "add", "base.txt"], check=True)
        subprocess.run(["git", "-C", str(child), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "protocol.file.allow=always", "submodule", "add", str(child), "vendor/sub2"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "add sub2"], check=True, capture_output=True)

        (self.repo / "base.txt").write_text("root change\n", encoding="utf-8")
        (self.repo / "vendor/sub2/base.txt").write_text("sub change\n", encoding="utf-8")
        (self.repo / " leading.txt").write_text("space\n", encoding="utf-8")

        msg = json.dumps({"commits": [{"id": "repo:single", "type": "feat", "title": "提交根仓修改与前导空格文件", "bullets": ["更新 base.txt 并新增前导空格文件"]}]})
        result = subprocess.run(
            ["python3", "-B", str(SCRIPT), "commit-session", "--repo", str(self.repo), "--include", "base.txt", "--include", " leading.txt", "--sign-mode", "unsigned", "--json"],
            input=msg,
            capture_output=True,
            text=True,
            env=clean_env(),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        complete = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(len(complete["results"]), 1)
        self.assertEqual(sorted(complete["results"][0]["paths"]), [" leading.txt", "base.txt"])

    def test_missing_gpg_binaries_and_non_utf8_diff_and_symlink_safety(self) -> None:
        # 1. Non-UTF8 GBK tracked file diff
        (self.repo / "gbk.txt").write_bytes("第一行中文\n".encode("gbk"))
        subprocess.run(["git", "-C", str(self.repo), "add", "gbk.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "add gbk"], check=True, capture_output=True)
        (self.repo / "gbk.txt").write_bytes("第二行中文修改\n".encode("gbk"))

        # 2. Untracked symlink pointing outside repo
        outside = Path(self.tempdir.name) / "outside_secret.txt"
        outside.write_text("SUPER_SECRET_VALUE_999\n", encoding="utf-8")
        os.symlink(outside, self.repo / "secret_link")

        excerpt = semantic_diff_excerpt(str(self.repo), ["gbk.txt", "secret_link"])
        self.assertNotIn("SUPER_SECRET_VALUE_999", excerpt["text"])
        self.assertIn("untracked symlink: secret_link", excerpt["text"])

        run = start_preflight(
            {
                "repo": str(self.repo),
                "coverage_baseline": {
                    "root_changed_files": ["gbk.txt", "secret_link"],
                    "required_pointer_updates": [],
                    "submodule_changes": [],
                },
                "commits": [{"repo_path": str(self.repo), "paths": ["gbk.txt", "secret_link"]}],
            }
        )
        self.assertTrue(finish_preflight(run)["passed"])

        # 3. Missing gpg / gpgconf on PATH in sign_mode=auto
        bin_dir = Path(self.tempdir.name) / "minimal_bin"
        bin_dir.mkdir()
        for tool in ("git", "sh", "sed", "uname", "basename", "tr"):
            found = shutil.which(tool)
            if found:
                os.symlink(found, bin_dir / tool)
        os.symlink(sys.executable, bin_dir / "python3")
        env_nogpg = clean_env()
        env_nogpg["PATH"] = str(bin_dir)
        inv = subprocess.run(
            [str(bin_dir / "python3"), "-B", str(SCRIPT), "inventory", "--repo", str(self.repo), "--sign-mode", "auto", "--json"],
            capture_output=True,
            text=True,
            env=env_nogpg,
        )
        self.assertEqual(inv.returncode, 0, inv.stderr)
        inv_payload = json.loads(inv.stdout)
        self.assertEqual(inv_payload["sign_context"]["suggested_sign_mode"], "unsigned")

    def test_fair_quota_semantic_diff_and_stdin_without_newline(self) -> None:
        (self.repo / "a_huge.py").write_text("".join(f"line_{i} = {i}\n" for i in range(800)), encoding="utf-8")
        (self.repo / "z_tail.py").write_text("def tail_marker():\n    return 42\n", encoding="utf-8")
        excerpt = semantic_diff_excerpt(str(self.repo), ["a_huge.py", "z_tail.py"], limit=3000)
        self.assertTrue(excerpt["truncated"])
        self.assertIn("diff outline (2 files)", excerpt["text"])
        self.assertIn("def tail_marker():", excerpt["text"])

        # Open stdin pipe writing JSON WITHOUT trailing newline
        proc = subprocess.Popen(
            ["python3", "-B", str(SCRIPT), "commit-session", "--repo", str(self.repo), "--sign-mode", "unsigned", "--json"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=0,
            env=clean_env(),
        )
        assert proc.stdin and proc.stdout and proc.stderr
        prepared = json.loads(proc.stdout.readline())
        self.assertEqual(prepared["phase"], "prepared")
        # Write without trailing '\n' and keep stdin open until complete arrives!
        proc.stdin.write(
            json.dumps({"commits": [{"id": "repo:single", "type": "feat", "title": "支持无换行流式消息读取", "bullets": ["验证大文件配额与无换行 stdin 解析"]}]})
        )
        proc.stdin.flush()
        complete_line = proc.stdout.readline()
        proc.stdin.close()
        proc.stdout.close()
        proc.stderr.close()
        self.assertEqual(proc.wait(timeout=10), 0)
        complete = json.loads(complete_line)
        self.assertEqual(complete["phase"], "complete")
        self.assertTrue(complete["ok"])

    def test_commit_session_reports_parse_error_on_malformed_stdin_json(self) -> None:
        (self.repo / "base.txt").write_text("updated\n", encoding="utf-8")
        result = subprocess.run(
            ["python3", "-B", str(SCRIPT), "commit-session", "--repo", str(self.repo), "--sign-mode", "unsigned", "--json"],
            input="{malformed_json",
            capture_output=True,
            text=True,
            env=clean_env(),
        )
        self.assertEqual(result.returncode, 13)
        err = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(err["error_code"], "MESSAGE_FILE_INVALID")
        self.assertIn("解析失败", err["message"])

    def test_readonly_submodule_git_dir_fails_fast_while_prepare_succeeds(self) -> None:
        child = Path(self.tempdir.name) / "ro_child"
        child.mkdir()
        init_git_repo(child)
        (child / "item.py").write_text("v = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(child), "add", "item.py"], check=True)
        subprocess.run(["git", "-C", str(child), "commit", "-m", "init child"], check=True, capture_output=True)

        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "protocol.file.allow=always", "submodule", "add", str(child), "vendor/ro"],
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "add ro sub"], check=True, capture_output=True)

        sub_repo = self.repo / "vendor/ro"
        (sub_repo / "item.py").write_text("v = 2\n", encoding="utf-8")
        sub_git_dir = Path(
            subprocess.run(["git", "-C", str(sub_repo), "rev-parse", "--git-dir"], capture_output=True, text=True, check=True).stdout.strip()
        )
        if not sub_git_dir.is_absolute():
            sub_git_dir = (sub_repo / sub_git_dir).resolve()
        sub_objects_dir = sub_git_dir / "objects"

        os.chmod(sub_objects_dir, 0o555)
        os.chmod(sub_git_dir, 0o555)
        try:
            # 1. Read-only prepare still succeeds
            prep_plan = Path(self.tempdir.name) / "ro-plan.json"
            prep = subprocess.run(
                ["python3", "-B", str(SCRIPT), "prepare", "--repo", str(self.repo), "--out", str(prep_plan), "--sign-mode", "unsigned", "--json"],
                capture_output=True,
                text=True,
                env=clean_env(),
            )
            self.assertEqual(prep.returncode, 0, prep.stdout + prep.stderr)
            self.assertTrue(json.loads(prep.stdout)["ok"])

            # 2. commit-session fails fast with GIT_DIR_READONLY before emitting phase=prepared
            session = subprocess.run(
                ["python3", "-B", str(SCRIPT), "commit-session", "--repo", str(self.repo), "--sign-mode", "unsigned", "--json"],
                input="",
                capture_output=True,
                text=True,
                env=clean_env(),
            )
            self.assertEqual(session.returncode, 24, session.stdout + session.stderr)
            lines = [line for line in session.stdout.splitlines() if line.strip()]
            self.assertEqual(len(lines), 1)
            err = json.loads(lines[0])
            self.assertEqual(err["error_code"], "GIT_DIR_READONLY")
            readonly_repos = err["details"]["readonly_repos"]
            self.assertTrue(any(item["repo_path"] == str(sub_repo) for item in readonly_repos))

            # 3. fast-commit and apply-plan also fail fast with GIT_DIR_READONLY
            msg_file = Path("/tmp") / f"commit-messages-ro-{os.getpid():06d}.json"
            self.addCleanup(lambda: msg_file.exists() and msg_file.unlink())
            msg_file.write_text(
                json.dumps(
                    {
                        "commits": [
                            {"id": "submodule-internal:vendor/ro", "type": "feat", "title": "更新子模块", "bullets": ["更新 item.py"]},
                            {"id": "repo:submodule-pointers", "type": "chore", "title": "同步子模块指针", "bullets": ["更新 vendor/ro 指针"]},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            fast = subprocess.run(
                ["python3", "-B", str(SCRIPT), "fast-commit", "--repo", str(self.repo), "--messages-file", str(msg_file), "--sign-mode", "unsigned", "--json"],
                capture_output=True,
                text=True,
                env=clean_env(),
            )
            self.assertEqual(fast.returncode, 24, fast.stdout + fast.stderr)
            self.assertEqual(json.loads(fast.stdout)["error_code"], "GIT_DIR_READONLY")

            applied = subprocess.run(
                ["python3", "-B", str(SCRIPT), "apply-plan", "--plan-file", str(prep_plan), "--messages-file", str(msg_file), "--repo", str(self.repo), "--sign-mode", "unsigned", "--json"],
                capture_output=True,
                text=True,
                env=clean_env(),
            )
            self.assertEqual(applied.returncode, 24, applied.stdout + applied.stderr)
            self.assertEqual(json.loads(applied.stdout)["error_code"], "GIT_DIR_READONLY")
        finally:
            os.chmod(sub_git_dir, 0o755)
            os.chmod(sub_objects_dir, 0o755)


if __name__ == "__main__":
    unittest.main()
