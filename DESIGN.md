# commit-skill DESIGN

## 设计目标

- 将 `commit` 技能托管为可独立分发的仓库，同时兼容 Antigravity、Codex、Claude Code 与 cc-switch
- 通过受限 JSON 协议 + 单入口多模块脚本架构，将确定性边界留在脚本、语义提炼留在 AI
- 将 `$commit` 的提交边界固定为“启动时扫描到的路径与内容快照”，避免执行期追赶后续新增改动
- **默认收敛为 1 个详尽的原子提交**，仅在跨子模块物理边界、改动明显正交互不相关、或用户显式要求拆分时才拆为多提交

## 方案选择

**最终选择：单入口 CLI (`commit_skill.py`) + 多模块 `lib/` + 单元/集成/Golden 测试**

## 关键决策

1. **技能主体放在 `skills/commit/`**，保留 `agents/openai.yaml`（Codex）与 `.claude-plugin/marketplace.json`（Claude Code）。

2. **收敛式单提交优先 + 同源耦合单元 `unit_ids` 桶归并**
   - `split_mode=auto`（默认）：
     - 单一功能模块（含同源测试、文档、配置）直接快路收敛为 1 个 `repo:single` 提交；
     - 跨多个独立功能模块时在模板中附带 `candidate_units`（源码与对应单测按归一化 stem 自动同源吸附，绝不拆散），但默认仍收敛为 `repo:single`，仅在改动明显正交、无法诚实共用单一 `type: title` 时允许 AI 通过 `commits[].unit_ids` 拆分为多个根仓提交。
   - `split_mode=split`（显式分开提交）：按同源耦合单元预拆为 `repo:u1..uk`，允许直接按 `id` 填写或用 `unit_ids` 归并。
   - `split_mode=single`（显式单次提交）：根仓强制固定为 1 个提交。
   - 子模块物理边界始终独立：每个 dirty 子模块 1 个 `submodule_internal` 提交，且校验所有包含脏子模块路径的根仓提交必须晚于其 `submodule_internal` 提交。
   - AI 永远不能直接填写 `paths`；使用 `unit_ids` 时由脚本做精确集合划分校验（非空、两两无交集、并集等于全部 `candidate_units`）。

3. **两级水位均分语义摘要（Full Outline + Fair-Quota Semantic Diff）**
   - `diff_summary.outline` 全量提取每个变更文件的动作与 `@@ ... @@` 函数/类签名上下文，消除后序文件盲区；
   - `semantic_diff` 采用总预算 `24 KB` 的水位均分（小文件全量保留，大文件平分剩余配额），且对未跟踪符号链接仅读取 `readlink` 目标（绝不解引用仓外文件）、对普通未跟踪文件定长读取前 4 KB（避免大文件撑爆内存或特殊文件阻塞）。

4. **message 兜底审计**
   - AI 提供非空语义 `bullets` 时完整保留语义表达，跳过结构性模板词追加；
   - 仅当 `bullets` 为空时，由 `apply_message_coverage()` 自动补齐结构性兜底说明并记录 `message_coverage_audit`。

5. **基于 `HEAD` 独立临时索引的提交隔离事务与 preflight 零写对象库**
   - `preflight` 与 `executor` 共用 `isolated_index_env()`：在私有临时目录中以 `git read-tree HEAD` 初始化 `GIT_INDEX_FILE`（无 `HEAD` 时从空索引开始），仅暂存本次 commit 的快照路径（同时从源索引继承已暂存删除的再生忽略文件及 `git mv` 重命名源路径删除）；
   - `preflight._diff_check()` 启用 `isolate_objects=True`，将 `GIT_OBJECT_DIRECTORY` 指向临时目录并通过 `GIT_ALTERNATE_OBJECT_DIRECTORIES` 只读引用真实对象库，确保 preflight 阶段绝不向主仓或子模块 `.git/objects` 写入悬空松散对象；
   - 写提交入口（`commit-session` / `fast-commit` / `apply-plan` / 非 `--dry-run` 的 `commit`）在调用模型或等待 stdin 前先做 `.git` / `objects` / `refs` 可写性预检，若处于只读挂载 `.git` 的沙盒环境中立即以 `GIT_DIR_READONLY`（退出码 `24`）快速失败；同时 `SKILL.md` 对 Antigravity 等默认只读挂载 `.git`、隔离 `~/.gnupg` 并断网的宿主显式声明首次调用直接设置 `BypassSandbox: true` 及使用字面量绝对路径命令形状，从源头消除沙盒内试跑重试与前缀匹配失效；
   - 预先 `git add` 但被 `--exclude` / `--include` 排除的文件绝不会被顺带提交，多提交计划之间也互不串扰；
   - 提交成功后仅将已提交路径同步回主 `.git/index`（`git reset -q HEAD -- <paths>`），提交失败时主 `.git/index` 零污染。

6. **单进程 `commit-session` 与流式容错**
   - `commit-session` 首行输出单行 NDJSON `phase=prepared`，流式按字节块解析 stdin JSON（不依赖末尾换行符 `\n`），错误与 `phase=complete` 均保持单行 JSON 输出；自动分配的临时 plan 与 messages 文件在会话结束时自动清理。
   - `run_cmd` 统一以 UTF-8 `errors="replace"` 解码并捕获缺失二进制（如无 `gnupg` 容器环境缺失 `gpg`/`gpgconf` 时在 `auto` 模式下平滑降级为 `unsigned`）。

7. **preflight 信任边界与进程组清理**
   - 仅读取根仓库的 `.commit-skill.json`（不执行第三方子模块内的同名配置），以 `shell=False`、`start_new_session=True` 并行运行测试；超时或取消时按进程组清理整棵子进程树。

8. **可选 custom model backend 与 `$commit doctor` 入口分流**
   - `commit_url` / `commit_key` / `commit_model` 三项齐全时调用 OpenAI-compatible `/chat/completions`，失败重试 2 次后默认经 `phase=fallback` 交回宿主 stdin，`--require-custom-model` 下直接阻断。
   - 显式 `$commit` 首 token 为 `doctor` 时进入只读脱敏诊断（`--probe` 发送无仓库数据的严格 `ok` 探测）。

## 已知限制

- 若用户在 `$commit` 执行期间又新增工作区改动，新路径将留待下一次 `$commit`（在 `postflight.post_snapshot_changes` 中提示）；若快照内同路径内容漂移，本轮会以 `COVERAGE_GAP` 中止重跑。
- `sign-mode=auto` 在无 TTY 或只读 `~/.gnupg` 沙箱下无法唤醒 `pinentry` 时会自动回退到无签名提交；若需强制签名失败即阻断，应显式传 `--sign-mode signed`。

## 变更历史

### 2026-12-22 - Antigravity 沙箱外权限前置直申与低位 PID 测试后缀修复

**变更内容**:
1. 在 `skills/commit/SKILL.md` 核心约束、资源路径解析、入口分流与默认执行链中，显式声明 Antigravity 宿主下 `commit-session`、`fast-commit`、`apply-plan` 与 `doctor --probe` 首次调用 `run_command` 必须直接传入 `BypassSandbox: true`（纯静态 `doctor` 与临时文件准备保持沙箱内执行），并要求使用解析后的纯字面量脚本绝对路径以兼容命令前缀自动放行；
2. 同步更新 `executor.py` 的 `GIT_DIR_READONLY` 提示、`references/{error-codes,safety}.md`、`README.md` 与 `DESIGN.md`；
3. 修复 `test_isolation_and_regressions.py` 在沙箱低位 PID（`< 100`）下 `commit-messages-ro-<pid>.json` 随机段不足 6 位误触发 `INVALID_ARGUMENT` 的问题，并在 `test_entrypoint.py` 新增 `SKILL.md` Antigravity 前置提权与字面量路径规范回归测试。

**变更理由**: Antigravity 默认执行“除非明确另有说明，否则先在标准沙箱内尝试”的规则；此前 `SKILL.md` 采用“若 `.git` 只读或返回 `24` 时改在沙盒外执行”的被动兜底措辞，导致模型每次 `/commit` 先在沙箱内空跑一轮触发 `GIT_DIR_READONLY` 后才二次申请沙箱外权限。

**影响范围**: `skills/commit/{SKILL.md,references/error-codes.md,references/safety.md,scripts/lib/executor.py,tests/test_entrypoint.py,tests/test_isolation_and_regressions.py}`、`README.md`、`DESIGN.md`。

### 2026-12-15 - preflight 零写临时对象库隔离与 `.git` 只读快速失败（`GIT_DIR_READONLY`）

**变更内容**:
1. `isolated_index_env()` 新增 `isolate_objects=True` 模式，在 `preflight._diff_check()` 中将 `GIT_OBJECT_DIRECTORY` 隔离至临时目录并将真实 `objects` 目录加入 `GIT_ALTERNATE_OBJECT_DIRECTORIES`，消除 preflight 向主仓/子模块 `.git/objects` 写入松散对象的问题；
2. 新增 `ErrorCode.GIT_DIR_READONLY = 24` 与 `ensure_plan_git_writable()`，在 `commit-session` / `fast-commit` / `apply-plan` 执行前对目标主仓与子模块的 `.git` / `objects` / `refs` 做零写可写性检查，避免只读 `.git` 沙盒下误报 `PREFLIGHT_FAILED` 或浪费模型调用；
3. 补充 `SKILL.md`、`references/error-codes.md`、`references/safety.md` 说明以及只读 `.git` / 子模块对象库隔离单测与集成测试。

**变更理由**: 沙盒通常将工作区 `.git`（含子模块 `.git/modules/*`）挂载为只读；此前 `preflight` 会向真实对象库写临时 blob 导致误报 `PREFLIGHT_FAILED`，且失败信息容易被误解为子模块临时文件缺陷。

**影响范围**: `skills/commit/scripts/lib/{errors,executor,preflight,cli}.py`、`skills/commit/tests/{test_preflight,test_isolation_and_regressions}.py`、`skills/commit/{SKILL.md,references/error-codes.md,references/safety.md}`、`DESIGN.md`。

### 2026-12-05 - 默认单提交详尽收敛、`unit_ids` 弹性拆分与提交索引隔离修复

**变更内容**:
1. 新增 `units.py` 与 `session_io.py`，激活 `split_mode={auto,single,split}`：默认收敛为 1 个详尽的原子提交，支持跨多独立功能模块或显式 `split` 下基于同源耦合单元 `unit_ids` 的精确集合划分拆分；
2. 升级 `process.py` 与 `messages.py`：引入全文件 `outline` + `24 KB` 水位均分 `semantic_diff`，修复未跟踪符号链接解引用、大文件全量读入内存、非 UTF-8 diff 解码崩溃与缺失 `gpg`/`gpgconf` 未捕获异常；
3. 重构 `executor.py`、`preflight.py`、`postflight.py`、`inventory.py`、`coverage.py`：引入基于 `HEAD` 的独立临时索引提交隔离（防止预暂存排除文件被顺带提交），统一子模块 `status --porcelain -z` 解析，修复根仓前导空格路径、裸 `inner_path` 跨仓误匹配、子模块部分提交后检假阳性、根仓指针提交顺序校验绕过、进程组清理与 `test_preflight.py` 沙箱 GPG 环境隔离。

**变更理由**: 在不牺牲“AI 不触碰真实路径、单轮交互、100% 快照覆盖”的前提下，同时解决单提交细节截断与正交混杂改动无法安全拆分的问题，并彻底闭环索引隔离与边界异常缺陷。

**影响范围**: `skills/commit/scripts/lib/*.py`、`skills/commit/tests/*`、`skills/commit/{SKILL.md,agents/openai.yaml,references/*}`、`.claude-plugin/marketplace.json`、`README.md`、`DESIGN.md`。

### 2026-09-22 - custom model 全链路边界与 `$commit doctor` 分流

**变更内容**: 新增 `commit_*` / `COMMIT_*` 环境变量解析、脱敏 `doctor`（含 `--probe`）、两次重试后 `phase=fallback` 回退及 `--require-custom-model` 强约束。

### 2026-09-21 - 单进程 `commit-session` 与内建 preflight / 验签 / postflight

**变更内容**: 新增 `commit-session` 单进程交互链，内建临时索引 `git diff --check`、并行 `.commit-skill.json` 测试、signed commit 验签与最终 fingerprint 核验。

### 2026-06-06 - 收紧为 message-only AI 快路

**变更内容**: 新增 `message-template` 与 `messages-file` 校验合并流程，将计划固化、coverage、签名与实际 Git 执行全部下沉至脚本。

### 2026-05-04 - 拆分 references 与单次扫描快照边界

**变更内容**: 将细则拆入 `skills/commit/references/`，并以 `coverage_baseline` + 文件指纹固定单次快照提交边界。

### 2026-04-14 - 初始化仓库与多模块 plan JSON 架构

**变更内容**: 建立 `commit-skill` 独立仓库结构，完成单入口 CLI + `lib` 多模块与测试骨架。
