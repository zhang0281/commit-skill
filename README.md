# commit-skill

用于托管 `commit` 技能的独立 GitHub 仓库；现约束为**只提交执行 `$commit` 当下扫描到的路径与内容快照**，并**默认收敛为 1 个详尽的原子提交**（仅在跨子模块物理边界、改动明显正交互不相关、或用户显式要求拆分时才拆为多提交）。

## 目录结构

```text
commit-skill/
├── README.md
├── DESIGN.md
├── .commit-skill.json       # 可选：session 内并行运行的仓库根级 preflight tests
├── .claude-plugin/
│   └── marketplace.json
└── skills/
    └── commit/
        ├── SKILL.md
        ├── agents/
        │   └── openai.yaml
        ├── references/
        │   ├── plan-schema.md
        │   ├── signing.md
        │   ├── submodules.md
        │   ├── error-codes.md
        │   └── safety.md
        ├── scripts/
        │   ├── commit_skill.py
        │   └── lib/
        │       ├── cli.py
        │       ├── cli_parsers.py
        │       ├── coverage.py
        │       ├── errors.py
        │       ├── executor.py
        │       ├── inventory.py
        │       ├── messages.py
        │       ├── model_backend.py
        │       ├── model_config.py
        │       ├── models.py
        │       ├── planner.py
        │       ├── postflight.py
        │       ├── preflight.py
        │       ├── process.py
        │       ├── session_io.py
        │       ├── signing.py
        │       └── units.py
        └── tests/
```

## 架构

本仓库的 `commit` skill 采用 **AI 仅负责语义 message（及可选 `unit_ids` 桶归并）+ 脚本全权执行** 的混合模式：

- **AI**：负责填写 `type/title/bullets`；当模板给出 `candidate_units` 时，可在正交无关改动或显式 `--split-mode split` 下通过 `unit_ids` 归并拆分，但绝不直接编辑真实文件路径。
- **脚本**：负责 inventory、同源耦合单元固化、两级水位均分 `semantic_diff`、message merge、preflight、coverage、submodule 顺序、独立临时索引提交、签名、验签与最终 clean-tree/fingerprint 核验。
- **默认单提交优先（Convergent Single-First）**：
  - `split_mode=auto`（默认）：内聚改动直接固定为 1 个根仓 commit（`repo:single`），通过全文件 `diff_summary.outline` + 公平配额 diff 写出详尽的多条语义 bullets；当检测到多个独立功能模块时开放 `candidate_units`，默认仍收敛为 1 个原子提交，仅在改动明显正交、无法诚实共用单一标题时按 `unit_ids` 拆分为多个根仓提交。
  - `split_mode=split`（显式分开提交）：按同源耦合单元（源码自动吸附对应单测）预拆为多个候选提交，支持按 `id` 填写或用 `unit_ids` 二次归并。
  - `split_mode=single`（显式合并提交）：根仓强制固定为 1 个 commit。
  - 子模块物理边界：每个 dirty submodule 固定 1 个 `submodule_internal` commit，并在根仓记录 gitlink 更新。
- **message 兜底机制**：AI 已提供语义 `bullets` 时优先保留语义表达；仅当 `bullets` 为空时由 `message_coverage_audit` 自动补齐结构性兜底说明。
- **独立临时索引隔离**：`preflight` 与 `executor` 均基于 `HEAD` 初始化独立临时 Git index 暂存本次目标路径，预先 `git add` 但被排除的文件绝不会被顺带提交，提交失败也不会污染主 `.git/index`。
- **单次快照原则**：`coverage_baseline` 固定本轮 `$commit` 起手时的路径与 fingerprint；后续新路径或同路径内容漂移不会被顺带提交。
- **渐进披露**：`SKILL.md` 只保留主流程，schema / signing / submodule / error codes / safety 细则拆入 `skills/commit/references/`。

## `$commit` 入口分流

`$commit` 的一级子命令由首 token 区分，不会吞掉原有自然语言：

- `$commit doctor`：只读查看当前 custom model 配置，不启动提交流程。
- `$commit doctor --probe`：发送不含仓库内容的短请求，要求模型严格回复 `ok`。
- `$commit doctor 请实际验证模型`：自然语言仅用于选择 doctor 行为，等价于 `doctor --probe`。
- `$commit 只提交 src/api.py`：首 token 不是保留子命令，继续走原有自然语言提交路由。
- 要提交名为 `doctor` 的路径，请写 `$commit 提交 doctor`，避免与诊断子命令混淆。

这属于 skill-level 路由，并非 zsh shell 的 Tab completion；当前只把 `doctor` 暴露为 `$commit` 一级子命令，其余脚本命令仍按“脚本子命令”章节直接调用。

## 可选模型配置

`commit-session` 默认沿用宿主 AI 的 stdin message 流程。需要让 skill 自行调用 OpenAI-compatible Chat Completions 时，在 `zshrc` 中导出：

```zsh
export commit_url='http://127.0.0.1:23000/v1'
export commit_key='your-api-key'
export commit_model='your-model'
```

可选 `commit_timeout`（默认 90 秒，最大 600 秒）；同时支持对应的大写 `COMMIT_*` 别名。三项 `url/key/model` 齐全才启用 custom backend；全部未设置则保持宿主 stdin 逻辑，部分设置或非法值会以 `MODEL_CONFIG_INVALID` fail closed。

诊断（API key 只显示脱敏 preview）：

```bash
python3 "$COMMIT_SKILL_SCRIPT" doctor --json
python3 "$COMMIT_SKILL_SCRIPT" doctor --probe --json
```

普通 `doctor` 只做本地配置检查，不发送网络请求。显式 `doctor --probe` 发送不含仓库内容的极短请求并要求严格回复小写 `ok`。请求、响应或 message schema 失败会重试 2 次（共最多 3 次）；仍失败时输出 `phase=fallback` 交回宿主 AI，加 `--require-custom-model` 则直接以 `MODEL_REQUEST_FAILED` 终止。

## 兼容性

- **Antigravity**：安装至技能目录（如 `~/.gemini/config/skills/commit/`）后支持 `/commit` 调用；`SKILL.md` 显式声明对写提交流程（`commit-session` / `fast-commit` / `apply-plan`）与 `doctor --probe` 首次调用直接开启 `BypassSandbox: true` 并使用纯字面量脚本绝对路径（适配命令前缀自动放行），避免在标准沙箱内空跑触发 `GIT_DIR_READONLY`
- **Codex**：通过 `skills/commit/agents/openai.yaml` 暴露 metadata
- **Claude Code**：通过仓库根 `.claude-plugin/marketplace.json` 暴露 marketplace 信息
- 各宿主共享同一份 `skills/commit/SKILL.md` 与 `skills/commit/scripts/` 逻辑

## 默认工作流

1. `commit-session --repo .`：在可保持 stdin 的持久交互进程中启动脚本并固化 snapshot，输出 `phase=prepared` 与 message template（内含 `diff_summary.outline` 与公平配额 `semantic_diff`）
2. AI 通过同一进程 stdin 回写允许填写的 `id/type/title/bullets`（或在 `candidate_units` 场景下使用 `unit_ids` 归并拆分）；无需末尾强制换行也可被流式解析，临时 plan/messages 文件在会话结束时自动清理
3. 同一进程输出 `phase=complete`，基于独立临时索引完成 merge、preflight、coverage、签名、实际提交、验签、主索引同步和最终 inventory
4. 宿主不支持保持 stdin，或首轮返回 `commit-session 未收到 messages JSON` 时，依据 template 写入新的 `/tmp/commit-messages-<random>.json`，退回 `fast-commit --messages-file ...`

无改动时，`commit-session` 直接输出 `phase=complete` + `noop`，不等待 stdin，也不做 GPG signing probe。

已暂存删除的缓存文件即使在磁盘上重新生成，只要它已被忽略，脚本仍提交删除并保留本地缓存；已跟踪文件位于被忽略目录（如 `.code-abyss/` 或 `__pycache__/`）时，脚本按固定快照使用 `git add --update` 暂存；未跟踪符号链接只记录链接目标而不解引用外部文件内容。

## message-only 硬限制

- AI 不得直接修改或传入：
  - `paths`
  - `repo_path`
  - `sign_mode`
  - `coverage_baseline`
- 使用 `id` 时须与计划候选集合及顺序一致；使用 `unit_ids` 时须对 `candidate_units` 构成不重不漏的精确集合划分，且 `submodule-internal:*` 必须保持原顺序在前
- `apply-plan` 会在真正提交前自动执行 coverage；快照外路径、重复路径、pointer 顺序错误、fingerprint drift 一律拦截

## 脚本子命令

- `inventory`：调试库存信息
- `plan`：生成结构化计划 JSON
- `prepare`：一次生成计划与 AI message template（模板调试路径）
- `fast-commit`：消费 AI messages JSON，一次完成 prepare 与最终提交
- `commit-session`：单进程输出 template、接收 AI message 并完成最终提交（默认 fast path）
- `doctor`：查看 custom model 环境变量的生效状态（脱敏）；`--probe` 做严格 `ok` 实际探测
- `message-template`：生成 AI 专用的 message JSON 模板
- `coverage`：按参数或 plan JSON 执行覆盖校验
- `apply-plan`：执行最终计划
- `commit`：直接执行单个 commit（调试用途）

## 测试

```bash
python3 -m unittest discover -s skills/commit/tests -p 'test_*.py'
```

- `skills/commit/tests/test_golden.py`：对 `plan` 与 `message-template` 的稳定 JSON 输出做 golden snapshot 校验
- `skills/commit/tests/golden/`：保存归一化后的参考输出，避免重构后行为无意漂移
