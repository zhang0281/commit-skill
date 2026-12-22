---
name: commit
description: 拆分并创建规范 Git 提交。Use when Antigravity, Codex, or Claude Code needs to inspect working tree changes, default to converging cohesive changes into one detailed atomic commit (splitting only across submodule boundaries, genuinely orthogonal concerns, or explicit split requests), and hand plan validation, coverage audit, isolated staging, signing, and git commit execution entirely to scripts under hard constraints.
---

# Commit

将执行 `$commit` 当下扫描到的路径与内容快照，整理为规范的 Git 提交：**默认收敛为 1 个详尽的原子提交，仅在跨子模块物理边界、改动明显正交互不相关、或用户显式要求拆分时才拆为多提交**。

## Core Constraints

- **AI 只负责（默认 host mode）**：生成提交的 `type/title/bullets`（以及在开放 `candidate_units` 且确需拆分时指定 `unit_ids` 桶归并）；若 `message_source=custom-model`，该生成步骤由配置的 endpoint 完成，宿主 AI 不得回写 message，除非脚本随后输出 `phase=fallback`。
- **脚本负责**：扫描、耦合单元固化、两级语义摘要、message merge、精确覆盖校验、独立临时索引暂存、signing、submodule 顺序、`git commit`、验签与 postflight。
- **默认快路**：`commit-session` 单进程交互链；脚本先固化 snapshot 并输出 template，AI 回写 message 后同一进程完成 apply 与最终核验。
- **默认边界（单提交优先）**：
  - 内聚根仓改动（含同特性的源码、测试、文档、配置）：**收敛为 1 个详尽的原子 commit**，通过多条具体语义 bullets 展开各模块变更细节。
  - 多子模块物理边界：每个 dirty 子模块固定 **1 个 `submodule_internal` commit**，并在根仓记录 gitlink 更新。
  - 正交混杂改动或显式拆分（`split_mode=split`）：当 `message_template` 提供 `candidate_units` 且各单元属于互不相关的独立改动（或 `split_policy=split`）时，使用 `commits[].unit_ids` 对全部 `candidate_units` 做不重不漏归并拆分。
- **硬限制**：不得让 AI 传入或修改 `paths/repo_path/sign_mode/coverage_baseline`；不得丢弃或重复任何 `id` / `unit_id`。
- **执行约束**：不要手写会改变仓库状态的 Git 命令；不要启用子代理；不要输出冗长过程说明。加载本 skill 后立即执行，不要先搜索 memory，不要读取其他 skill，也不要另跑 `git diff`、tests、coverage、inventory 或 `git verify-commit`。仅当脚本返回非零错误码时读取对应 reference。
- **宿主沙箱与权限前置约束（Antigravity 必读）**：在 **Antigravity** 中，标准沙箱会将 `.git`（含子模块 `.git/modules/*`）只读挂载、隔离 `~/.gnupg`（导致 GPG 无法签名或被静默降级）并阻断外部网络（导致 `commit_url` 自定义模型与 `doctor --probe` 无法访问）。因此在 Antigravity 中执行 `commit-session`、`fast-commit`、`apply-plan` 及 `doctor --probe` 时，**首次调用 `run_command` 就必须直接传入 `BypassSandbox: true` 申请沙箱外权限**（命中系统沙箱规则的“明确另有说明”豁免，**禁止**先在标准沙箱内试跑触发 `GIT_DIR_READONLY` 后再重试）；仅不带 `--probe` 的纯静态 `doctor` 保持在标准沙箱内运行，`fast-commit` 所需的 `/tmp/commit-messages-<random>.json` 也先用文件工具或在沙箱内写好后再单独对 `fast-commit` 申请沙箱外执行。在 Codex / Claude Code 等其他沙箱宿主中，若宿主沙箱限制 `.git` / GPG / 网络同样直接申请沙箱外执行，或在收到 `GIT_DIR_READONLY`（退出码 `24`）时立即改在沙箱外执行。

## 资源路径解析（防止误找项目目录）

执行任何 `scripts/` 或读取 `references/` 前，先把**本 skill 根目录**解析成绝对路径，并在命令中使用该绝对路径：

- `COMMIT_SKILL_DIR` = 当前 `SKILL.md` 所在目录的绝对路径。
- `COMMIT_SKILL_SCRIPT="$COMMIT_SKILL_DIR/scripts/commit_skill.py"`。
- **保持纯字面量命令格式（适配 Always Allow 前缀匹配）**：调用命令时直接将下方示例中的 `"$COMMIT_SKILL_SCRIPT"` 替换为解析后的**纯字面量绝对路径**（例如 `python3 /abs/path/to/scripts/commit_skill.py ...`），**不要**在命令行中保留 `$COMMIT_SKILL_SCRIPT` 变量展开、`$(...)` 命令替换或拼接 `COMMIT_SKILL_SCRIPT=... &&`，确保宿主（如 Antigravity）按命令前缀自动放行稳定生效。
- 不要写死某台机器上的安装路径；启动宿主的项目目录只作为目标仓库传给 `--repo`（如 `--repo .`）。

## `$commit` 入口与子命令分流

只检查 `$commit` 后的**第一个非空 token**：

- 首 token 严格为 `doctor`：执行 `python3 "$COMMIT_SKILL_SCRIPT" doctor --json`，不启动 `commit-session`（纯本地静态检查，在标准沙箱内直接执行）。
- `$commit doctor --probe`（或 `doctor` 后自然语言要求实际验证模型）：执行 `doctor --probe --json`（需访问模型网络端点；在 Antigravity 中首次调用即须设 `BypassSandbox: true`）。
- 首 token 不是 `doctor`：整段 suffix 按提交要求处理，例如 `$commit 只提交 src/api.py`；若要提交名为 `doctor` 的路径，请写 `$commit 提交 doctor`。

## 可选模型 backend 与配置诊断

若希望由 commit skill 自行调用 OpenAI-compatible Chat Completions，可在 `zshrc` 中 `export`：

```zsh
export commit_url='http://127.0.0.1:23000/v1'
export commit_key='your-api-key'
export commit_model='your-model'
export commit_timeout='90'   # 可选：0 < timeout <= 600
```

兼容 `COMMIT_URL` / `COMMIT_KEY` / `COMMIT_MODEL` / `COMMIT_TIMEOUT` 等大写别名：

- 三项齐全有效时，`phase=prepared` 标记 `message_source=custom-model`；失败重试 2 次后输出 `phase=fallback` 交回宿主 AI；加 `--require-custom-model` 则直接返回 `MODEL_CONFIG_INVALID` 或 `MODEL_REQUEST_FAILED`。
- 诊断命令：`python3 "$COMMIT_SKILL_SCRIPT" doctor [--probe] --json`。

## 使用方式与参数归一

- `$commit` → `split_mode=auto`、`sign_mode=auto`
- `$commit 只提交 src/api.py 和 src/utils.py` → `--include`
- `$commit 不提交 docs` → `--exclude`
- `$commit 单次提交` / `$commit 合并提交` → `--split-mode single`
- `$commit 分开提交` → `--split-mode split`
- `$commit 签名提交` / `$commit 启用 GPG` → `--sign-mode signed`
- `$commit 不签名` / `$commit 禁用 GPG` → `--sign-mode unsigned`

## 默认执行链

### 1) 启动 commit-session 并固化 snapshot

此命令须运行在能保持 stdin/stdout 的交互进程中（如持久 terminal、后台交互任务或带 `stdin=PIPE` 的 `Popen`），且需要目标仓库及子模块 `.git` 目录写权限、GPG Agent 访问权及可选 custom model 网络访问权：

- **Antigravity 宿主**：**首次调用 `run_command` 即必须直接设置 `BypassSandbox: true`**（标准沙箱只读挂载 `.git`、隔离 `~/.gnupg` 并断网），**禁止**先在标准沙箱内试跑；命令行直接填入 `commit_skill.py` 的字面量绝对路径。若进程转入后台等待 `stdin`（`message_source="stdin"` 或 `phase="fallback"`），通过 `manage_task`（`send_input`）向该任务写入 messages JSON。
- **其他沙箱宿主（Codex / Claude Code 等）**：若宿主沙箱限制 `.git` 写入、GPG 或网络，直接按宿主提权参数在沙箱外执行；若脚本返回 `GIT_DIR_READONLY`（退出码 `24`），立即改在沙箱外执行。

```bash
python3 "$COMMIT_SKILL_SCRIPT" commit-session --repo . --json
```

首行输出 `phase=prepared` JSON，内含 `message_template`（每个候选的 `diff_summary` 已提供全文件函数/符号级 `outline`、`detail_guidance` 与公平配额 `semantic_diff`，不得再跑独立 `git diff`）。若 `changed_count=0`，直接输出 `phase=complete`（`noop=true`）。

### 2) AI 回写 messages JSON

AI 读取 `phase=prepared` 后，向同一进程 stdin 写入一个 messages JSON 对象。

**默认场景（收敛为 1 个详尽的原子提交）**：

```json
{
  "commits": [
    {
      "id": "repo:single",
      "type": "feat",
      "title": "引入独立临时索引隔离并增强多模块语义摘要",
      "bullets": [
        "executor 与 preflight 共享基于 HEAD 的临时 Git 索引，防止已暂存排除文件泄漏提交",
        "semantic_diff 增加全文件函数签名大纲与水位均分配额，消除后序文件截断盲区",
        "补充预暂存隔离、非 UTF-8 diff 与子模块中文路径测试"
      ]
    }
  ]
}
```

**当 `message_template.candidate_units` 存在，且属于显式 `split_policy="split"` 或各单元明显正交互不相关时（按 `unit_ids` 桶归并拆分）**：

```json
{
  "commits": [
    {
      "unit_ids": ["u1"],
      "type": "fix",
      "title": "修复登录态空指针异常",
      "bullets": [
        "在会话刷新入口校验空令牌，避免未登录请求触发崩溃",
        "补充空令牌回归单测"
      ]
    },
    {
      "unit_ids": ["u2", "u3"],
      "type": "feat",
      "title": "新增报表 CSV 导出命令与使用说明",
      "bullets": [
        "实现按时间区间流式导出 CSV 并补充对应文档说明"
      ]
    }
  ]
}
```

规则与写作要求：

- **单提交优先**：`split_policy="auto-single-first"` 时，只要改动围绕同一主题或同一特性（含代码、测试、文档、配置），优先保留单个 `id: "repo:single"`，并用 **3~7 条具体语义 bullets** 把各模块做了什么、为什么做、影响了什么交代清楚；小改动保持 **1~3 条精炼 bullets**。
- **精确划分**：若使用 `unit_ids`，所有根仓条目的 `unit_ids` 必须对 `candidate_units` 构成不重不漏的划分；存在 `submodule-internal:<path>` 时必须保留原 `id` 排在最前。
- **禁止空洞套话**：不可使用 "整理改动"、"更新文档" 作为 title；**禁止**使用 "涉及 X"、"处理 N 个文件改动"、"包含 X 改动" 这类结构性统计词作为 bullets。
- 若因宿主立即关闭 stdin 收到 `commit-session 未收到 messages JSON`，依据刚才的 `message_template` 写入 `/tmp/commit-messages-<random>.json`，改跑一次 `fast-commit`。

### 3) 同一进程完成核验与隔离提交

回写 JSON 后，同一进程输出 `phase=complete` 并自动完成：

- message schema 与 `unit_ids` 集合划分校验（仅当 `bullets=[]` 时追加结构性兜底）
- preflight：独立临时索引 `git diff --check` + 根仓 `.commit-skill.json` 配置的并行 tests
- coverage 与 snapshot fingerprint drift 核验、submodule 顺序校验
- 基于独立临时索引的 `git commit`、GPG 签名/auto 回退、`git verify-commit` 验签及主索引同步
- 最终 `postflight`（clean-tree、remaining_changes 与 `post_snapshot_changes`）

`phase=complete` 即最终证据，AI 不得再补跑 `inventory`、`git status` 或 `git verify-commit`。

兼容非交互入口（仅当宿主无法保持 stdin 时使用；先用文件工具或在沙箱内写好 `/tmp/commit-messages-<random>.json`，再单独对下方 `fast-commit` 命令申请沙箱外权限，Antigravity 中首次调用即设 `BypassSandbox: true`）：

```bash
python3 "$COMMIT_SKILL_SCRIPT" fast-commit \
  --repo . \
  --messages-file /tmp/commit-messages-<random>.json \
  --json
```

## 何时读取 references

- 计划与 `candidate_units` / `unit_ids` 结构细则：读 `references/plan-schema.md`。
- 签名、GPG、fallback、`sign_mode`：读 `references/signing.md`。
- submodule internal / pointer、submodule include/exclude：读 `references/submodules.md`。
- 非零错误码、`ok=false`、`passed=false`：读 `references/error-codes.md`。
- 手动恢复、命令边界、临时索引隔离：读 `references/safety.md`。

## Response Format

最终回答尽量短，使用工程化字段：

- `summary`：一句话说明执行结果
- `plan`：candidate commits、执行步骤、coverage 结果
- `result`：commit SHA / title / files / signed / fallback
- `remaining`：剩余未提交项或失败点
- `next_step`：下一步
