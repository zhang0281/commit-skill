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
from lib.messages import build_message_template, merge_message_file
from lib.planner import build_plan
from lib.units import build_coupled_units, should_expose_units

SCRIPT = ROOT / "commit_skill.py"


def clean_env() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if not name.startswith(("commit_", "COMMIT_"))}


class UnitsAndSplitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.repo = Path(self.tempdir.name)
        subprocess.run(["git", "init", "-b", "main", str(self.repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "commit.gpgsign", "false"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True)
        (self.repo / "README.md").write_text("# base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "init"], check=True, capture_output=True)

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_coupled_units_bind_source_and_matching_tests(self) -> None:
        files = [
            "src/login.py",
            "tests/test_login.py",
            "src/export.py",
            "tests/test_export_lib.py",
            "README.md",
        ]
        units = build_coupled_units(files, [])
        by_paths = [unit["paths"] for unit in units]
        self.assertIn(["src/login.py", "tests/test_login.py"], by_paths)
        self.assertIn(["src/export.py", "tests/test_export_lib.py"], by_paths)
        self.assertTrue(should_expose_units("auto", units))
        self.assertFalse(should_expose_units("single", units))

    def test_auto_fast_path_converges_when_only_one_functional_module(self) -> None:
        (self.repo / "src").mkdir()
        (self.repo / "src" / "app.py").write_text("print('app')\n", encoding="utf-8")
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_app.py").write_text("assert True\n", encoding="utf-8")
        (self.repo / "README.md").write_text("# updated\n", encoding="utf-8")

        plan = build_plan(str(self.repo), [], [], "auto", "unsigned", lazy_signing=True)
        self.assertNotIn("candidate_units", plan)
        self.assertEqual(len(plan["commits"]), 1)
        self.assertEqual(plan["commits"][0]["id"], "repo:single")

    def test_auto_exposes_units_for_multi_module_and_supports_convergent_or_split(self) -> None:
        (self.repo / "src").mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / "src" / "login.py").write_text("def login():\n    return True\n", encoding="utf-8")
        (self.repo / "tests" / "test_login.py").write_text("def test_login():\n    assert True\n", encoding="utf-8")
        (self.repo / "src" / "export.py").write_text("def export_csv():\n    return 'a,b'\n", encoding="utf-8")
        (self.repo / "tests" / "test_export.py").write_text("def test_export():\n    assert True\n", encoding="utf-8")

        plan = build_plan(str(self.repo), [], [], "auto", "unsigned", lazy_signing=True)
        self.assertEqual(plan["split_policy"], "auto-single-first")
        self.assertEqual(len(plan["commits"]), 1)
        self.assertEqual(plan["commits"][0]["id"], "repo:single")
        self.assertEqual(len(plan["candidate_units"]), 2)

        # Path 1: AI converges to single detailed commit via repo:single
        converged = merge_message_file(
            plan,
            {
                "commits": [
                    {
                        "id": "repo:single",
                        "type": "feat",
                        "title": "新增登录校验与 CSV 导出能力",
                        "bullets": [
                            "实现 login 会话校验逻辑及对应单测",
                            "实现 export_csv 导出能力及对应单测",
                        ],
                    }
                ]
            },
        )
        self.assertEqual(len(converged["commits"]), 1)
        self.assertEqual(len(converged["commits"][0]["paths"]), 4)

        # Path 2: AI splits orthogonal units via unit_ids
        unit_ids = [unit["unit_id"] for unit in plan["candidate_units"]]
        split_merged = merge_message_file(
            plan,
            {
                "commits": [
                    {"unit_ids": [unit_ids[0]], "type": "feat", "title": "新增导出模块", "bullets": ["实现 CSV 导出"]},
                    {"unit_ids": [unit_ids[1]], "type": "fix", "title": "修复登录模块", "bullets": ["修复登录逻辑"]},
                ]
            },
        )
        self.assertEqual(len(split_merged["commits"]), 2)
        template = build_message_template(plan)
        self.assertEqual(template["split_policy"], "auto-single-first")
        self.assertEqual(len(template["candidate_units"]), 2)

    def test_unit_ids_validation_rejects_incomplete_duplicate_or_unknown_partition(self) -> None:
        (self.repo / "src").mkdir()
        (self.repo / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
        (self.repo / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
        plan = build_plan(str(self.repo), [], [], "auto", "unsigned", lazy_signing=True)
        u1, u2 = [unit["unit_id"] for unit in plan["candidate_units"]]

        # Missing u2
        with self.assertRaises(SkillError) as missing_ctx:
            merge_message_file(plan, {"commits": [{"unit_ids": [u1], "type": "feat", "title": "仅 u1", "bullets": ["x"]}]})
        self.assertEqual(missing_ctx.exception.code, ErrorCode.MESSAGE_FILE_INVALID)

        # Duplicate u1
        with self.assertRaises(SkillError) as dup_ctx:
            merge_message_file(
                plan,
                {
                    "commits": [
                        {"unit_ids": [u1], "type": "feat", "title": "提交一", "bullets": ["x"]},
                        {"unit_ids": [u1, u2], "type": "feat", "title": "提交二", "bullets": ["y"]},
                    ]
                },
            )
        self.assertEqual(dup_ctx.exception.code, ErrorCode.MESSAGE_FILE_INVALID)

        # Unknown unit id
        with self.assertRaises(SkillError) as unk_ctx:
            merge_message_file(
                plan,
                {"commits": [{"unit_ids": [u1, u2, "u99"], "type": "feat", "title": "未知单元", "bullets": ["x"]}]},
            )
        self.assertEqual(unk_ctx.exception.code, ErrorCode.MESSAGE_FILE_INVALID)

    def test_commit_session_splits_orthogonal_units_end_to_end(self) -> None:
        (self.repo / "src").mkdir()
        (self.repo / "tests").mkdir()
        (self.repo / "src" / "auth.py").write_text("def check_token(t):\n    return bool(t)\n", encoding="utf-8")
        (self.repo / "tests" / "test_auth.py").write_text("def test_auth():\n    assert True\n", encoding="utf-8")
        (self.repo / "src" / "report.py").write_text("def build_report():\n    return []\n", encoding="utf-8")
        (self.repo / "README.md").write_text("# updated docs\n", encoding="utf-8")

        proc = subprocess.Popen(
            ["python3", "-B", str(SCRIPT), "commit-session", "--repo", str(self.repo), "--sign-mode", "unsigned", "--json"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=clean_env(),
        )
        assert proc.stdin and proc.stdout and proc.stderr
        prepared = json.loads(proc.stdout.readline())
        units = prepared["message_template"]["candidate_units"]
        auth_units = [u["unit_id"] for u in units if "src/auth.py" in u["paths_preview"]]
        other_units = [u["unit_id"] for u in units if u["unit_id"] not in auth_units]
        proc.stdin.write(
            json.dumps(
                {
                    "commits": [
                        {"unit_ids": auth_units, "type": "fix", "title": "补齐令牌非空校验", "bullets": ["修复空令牌崩溃并补充单测"]},
                        {"unit_ids": other_units, "type": "feat", "title": "新增报表生成与说明文档", "bullets": ["实现报表构建入口并更新 README"]},
                    ]
                },
                ensure_ascii=False,
            )
        )
        proc.stdin.close()
        complete = json.loads(proc.stdout.read().splitlines()[-1])
        stderr = proc.stderr.read()
        proc.stdout.close()
        proc.stderr.close()
        self.assertEqual(proc.wait(timeout=10), 0, stderr)
        self.assertTrue(complete["ok"])
        self.assertEqual(len(complete["results"]), 2)
        self.assertTrue(complete["postflight"]["clean"])

        head_files = subprocess.run(
            ["git", "-C", str(self.repo), "show", "--name-only", "--format=", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        prev_files = subprocess.run(
            ["git", "-C", str(self.repo), "show", "--name-only", "--format=", "HEAD~1"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        self.assertEqual(sorted(prev_files), ["src/auth.py", "tests/test_auth.py"])
        self.assertEqual(sorted(head_files), ["README.md", "src/report.py"])

    def test_explicit_split_mode_pre_splits_even_single_code_plus_docs(self) -> None:
        (self.repo / "src").mkdir()
        (self.repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo / "README.md").write_text("# split docs\n", encoding="utf-8")

        plan = build_plan(str(self.repo), [], [], "split", "unsigned", lazy_signing=True)
        self.assertEqual(plan["split_policy"], "split")
        self.assertEqual(len(plan["commits"]), 2)
        self.assertEqual([c["id"] for c in plan["commits"]], ["repo:u1", "repo:u2"])

        single_plan = build_plan(str(self.repo), [], [], "single", "unsigned", lazy_signing=True)
        self.assertNotIn("candidate_units", single_plan)
        self.assertEqual(len(single_plan["commits"]), 1)


if __name__ == "__main__":
    unittest.main()
