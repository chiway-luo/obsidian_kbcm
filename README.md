# Obsidian Knowledge Base Construction Method

这是一套本地优先、可审计、可增量、可回退的 Obsidian AI 对话知识库构建方法。完整流程分为三步：

1. 将本机可读的 Codex 记录与 ChatGPT 官方导出导入新的 staging archive。
2. 使用 Codex `Stop` / `SubagentStop` Hook 持续同步后续 Codex 对话。
3. 使用 Organizer Skill 做只读审计和整理候选，使用 Reader Skill 按任务检索历史证据。

仓库只包含公开方法、参考工具、两个 Skill、Hook 示例和测试，不包含任何真实会话、账户资料、附件、Cookie 或凭据。

> [!IMPORTANT]
> 请始终把真实 archive、Codex session、ChatGPT 导出 ZIP、`conversations.json`、附件和同步状态放在本仓库之外。`.gitignore` 只能降低误提交风险，不能代替发布前人工检查；不要用 `git add -f` 绕过它。

## 配置前必读：命令占位符

本文命令中所有形如 `<...>` 的内容都是需要用户替换的**占位符**，不是已经定义的变量，也不是命令的一部分。运行命令前，必须用自己的真实值替换整个占位符，并去掉尖括号。

例如，下面的命令不能原样运行：

```bash
python3 -B tools/import_codex_archive.py \
  --archive-root "<EMPTY_STAGING_DIR>"
```

macOS / Linux 应改成类似：

```bash
python3 -B tools/import_codex_archive.py \
  --archive-root "/path/to/empty-staging"
```

Windows PowerShell 应改成类似：

```powershell
py -3 -X utf8 -B tools\import_codex_archive.py `
  --archive-root "C:\path\to\empty-staging"
```

如果把带引号的 `<EMPTY_STAGING_DIR>` 原样复制到终端，Shell 会把它作为实际目录名传给程序，可能在错误位置创建名为 `<EMPTY_STAGING_DIR>` 的目录。本文中的 `<REPOSITORY_URL>`、`<OFFICIAL_EXPORT_ZIP>`、`<ARCHIVE_ROOT>`、`<CODEX_HOME>`、`<PROJECT_ROOT>`、`<APPROVED_ROOT>` 等均遵循同一规则。

```mermaid
flowchart LR
    A["Codex 本地记录"] --> B["首次导入：空 staging"]
    C["ChatGPT 官方导出 ZIP"] --> B
    D["Codex Stop / SubagentStop"] --> E["未整理对话"]
    B --> F["Organizer：审计与整理候选"]
    E --> F
    B --> G["Reader：只读检索"]
    E --> G
```

## 仓库内容

| 路径 | 作用 |
|---|---|
| `tools/import_codex_archive.py` | 从本机可读的 Codex session 和 Markdown memory 创建首次快照 |
| `tools/import_chatgpt_export.py` | 将用户明确提供的 ChatGPT 官方导出 ZIP 增量导入 archive |
| `tools/sync_codex_conversations.py` | 将新增或变化的 Codex 对话同步到 `未整理对话` |
| `tools/archive_transaction.py` | 为增量导入与同步提供锁、写前备份、journal、回滚和中断恢复 |
| `tools/validate_archive.py` | 只读验证 Codex 正式层、ChatGPT 导入层和 Hook inbox 的身份、路径与哈希 |
| `examples/hooks.json.example` | `Stop` / `SubagentStop` 跨平台 Hook 模板 |
| `skills/obsidian-ai-memory-organizer` | 默认只读的完整性、身份、新鲜度和敏感特征审计流程 |
| `skills/obsidian-ai-memory-reader` | 严格只读、按相关性逐步扩展的历史检索流程 |
| `tests/` | 脱敏、路径边界、幂等、身份恢复和只读行为测试 |

所有 Python 工具要求 Python 3.10 或更高版本，只使用标准库，不需要 `pip install`。

## 安装依赖：macOS、Linux、Windows

先选择对应平台安装 Python 与 Git；Obsidian 可从[官方下载页](https://obsidian.md/download)安装，构建和审计时不要求 Obsidian 正在运行。

### macOS

可以使用 [Python.org 的 macOS 安装包](https://docs.python.org/3.13/using/mac.html)和 [Git for macOS](https://git-scm.com/install/mac)。如果已经安装 Homebrew，也可以运行：

```bash
brew install python@3.12 git
python3.12 --version
git --version
```

下文的 `python3` 应替换为机器上实际通过版本检查的 Python 3.10+ 命令。

### Linux

Debian / Ubuntu：

```bash
sudo apt update
sudo apt install -y python3 git
python3 --version
git --version
```

Fedora：

```bash
sudo dnf install python3 git
python3 --version
git --version
```

其他发行版请使用其官方包管理器，并参考 [Git for Linux](https://git-scm.com/install/linux.html)。

### Windows PowerShell

当前 Python 官方文档推荐使用 Python Install Manager：

```powershell
winget install 9NQ7512CXL7T -e --accept-package-agreements --disable-interactivity
py install 3.12
winget install --id Git.Git -e --source winget
py -3.12 --version
git --version
```

也可以使用 [Python for Windows](https://docs.python.org/3/using/windows.html) 与 [Git for Windows](https://git-scm.com/install/windows.html) 的图形安装程序。安装后若命令尚不可用，请重新打开终端。下文 Windows 命令使用 `py -3 -X utf8`。

克隆仓库：

```bash
git clone <REPOSITORY_URL>
cd obsidian_kbcm
```

## 第一步：首次导入 Codex 与 ChatGPT 记录

### 1.1 准备新的 staging archive

首次构建必须使用全新或完全为空的目录，并把它放在本仓库之外：

```text
<REPOSITORY_ROOT>/       # 只放公开代码
<EMPTY_STAGING_DIR>/     # 放真实导入结果
<OFFICIAL_EXPORT_ZIP>    # ChatGPT 官方导出原包
```

不要把首次构建器指向正在使用的 Vault，也不要自动覆盖、合并、移动或删除已有 archive。开始前最好结束仍在写入的 Codex 任务；如果报告显示来源在导入期间发生变化，应放弃该 staging，重新从空目录构建。

### 1.2 导入本机 Codex 记录

macOS / Linux：

```bash
python3 -B tools/import_codex_archive.py \
  --archive-root "<EMPTY_STAGING_DIR>"
```

Windows PowerShell：

```powershell
py -3 -X utf8 -B tools\import_codex_archive.py `
  --archive-root "C:\path\to\empty-staging"
```

工具默认从 `CODEX_HOME` 或当前用户的 Codex 数据目录读取。自定义位置应显式指定：

```bash
python3 -B tools/import_codex_archive.py \
  --archive-root "<EMPTY_STAGING_DIR>" \
  --codex-home "<CODEX_HOME>"
```

默认行为有意保守：

- 仅归档用户可见的用户/助手文本，排除 system/developer、隐藏分析、工具流量、内部上下文和 guardian 线程。
- 本机绝对来源路径默认不写入 archive；不要随意启用 `--include-source-paths`。
- 本地附件默认拒绝复制；只有明确需要时才重复使用 `--allowed-attachment-root "<APPROVED_ROOT>"` 授权具体根目录。
- Codex memory 默认只复制 `.md`；其他文本扩展必须用 `--memory-extension` 显式加入。
- 可见消息本身仍可能包含密码、Token、邮箱或其他个人信息，因此导入完成后必须审计。

### 1.3 导入 ChatGPT 官方 ZIP

在 ChatGPT 中进入“设置 → 数据控制 → 导出数据”，按 [OpenAI 官方导出说明](https://help.openai.com/en/articles/7260999-how-do-i-export-my-chatgpt-history-and-data)请求并下载 ZIP。

只接受用户明确提供的官方 ZIP，且工具必须在其中找到 `conversations.json`。不要把 ChatGPT 桌面应用缓存、浏览器缓存或来源不明的 JSON 当作正式导出。

macOS / Linux：

```bash
python3 -B tools/import_chatgpt_export.py \
  --zip "<OFFICIAL_EXPORT_ZIP>" \
  --archive-root "<EMPTY_STAGING_DIR>"
```

Windows PowerShell：

```powershell
py -3 -X utf8 -B tools\import_chatgpt_export.py `
  --zip "C:\path\to\official-export.zip" `
  --archive-root "C:\path\to\empty-staging"
```

导入器会检查 ZIP 路径、符号链接、成员数量、单文件大小、JSON 大小、总解压大小和压缩比；默认限制可以通过当前 `--help` 中的参数调整。它只复制会话实际引用的导出附件，并通过 `conversation_id` 与 `archive_key` 幂等更新同一笔记。增量写入受锁和 journal 保护：普通异常会回滚，进程在提交中断时则由下一次运行先恢复。不要在仓库目录中解压官方 ZIP。

### 1.4 审计并采用 staging

先运行确定性的三层验证器：

```bash
python3 -B tools/validate_archive.py \
  --archive-root "<EMPTY_STAGING_DIR>"
```

Windows 将 `python3` 替换为 `py -3 -X utf8`。然后运行 Organizer 的只读结构与敏感特征审计：

macOS / Linux：

```bash
python3 -B skills/obsidian-ai-memory-organizer/scripts/audit_archive.py \
  --archive-root "<EMPTY_STAGING_DIR>" \
  --scan-sensitive
```

Windows PowerShell：

```powershell
py -3 -X utf8 -B skills\obsidian-ai-memory-organizer\scripts\audit_archive.py `
  --archive-root "C:\path\to\empty-staging" `
  --scan-sensitive
```

验证器核对 Codex、ChatGPT 与后续同步层的清单、相对路径、来源身份、稳定键、输出哈希和 frontmatter；Organizer 敏感扫描只报告类别、archive 相对路径和行号，不打印匹配值。扫描是启发式检查，不能覆盖所有二进制附件、编码或新型凭据。

只有在阻断性错误为零、报告与清单一致且人工复核通过后，才把 staging 作为新的 Obsidian Vault 打开。若要并入已有 Vault，应先说明目录映射、文件所有权、冲突处理和回退方式，再获得明确批准；不要自动覆盖。

## 第二步：创建 Hook，持续计入后续记录

首次导入只是时间点快照。后续 Codex 对话由同一个同步器处理：根任务触发 `Stop`，普通子代理触发 `SubagentStop`，结果写入 `<ARCHIVE_ROOT>/未整理对话`。

> [!NOTE]
> Codex Hook 只能同步本机 Codex 对话，不能监听 chatgpt.com 的云端会话。后续 ChatGPT 云端变化应再次请求官方导出，并对同一 archive 重新运行 `import_chatgpt_export.py`；导入器按稳定身份更新，不按文件名猜测。

### 2.1 在启用 Hook 前建立一次 baseline

这一步记录已有 Codex session 的大小和修改时间，但不把旧会话重复写入 `未整理对话`：

```bash
python3 -B tools/sync_codex_conversations.py \
  --archive-root "<ARCHIVE_ROOT>" \
  --initialize-baseline
```

Windows 将 `python3` 替换为 `py -3 -X utf8`。Baseline 只应在首次正式导入完成、Hook 尚未启用时运行一次，不应代替日常 Hook。

### 2.2 创建或合并 `hooks.json`

Codex 官方文档列出的用户级位置是 `~/.codex/hooks.json`；项目级位置是 `<repo>/.codex/hooks.json`。项目级 Hook 只有在项目已受信任时才加载。完整规则见 [OpenAI Codex Hooks 文档](https://learn.chatgpt.com/docs/hooks)。

以 [`examples/hooks.json.example`](examples/hooks.json.example) 为模板，但不要直接把个人绝对路径写回仓库中的示例文件。把模板复制到目标配置后，在目标文件中替换脚本路径、archive 路径和 Python 命令。脚本与 archive 必须使用绝对路径，因为 Hook 会以当前 Codex session 的 `cwd` 运行；解释器应使用已经核验的绝对路径，或在 Windows 中使用 Python 官方 `py` launcher。

如果用户级 `hooks.json` 不存在，可以在完成占位符替换后复制；如果已经存在，必须人工合并 `Stop` 和 `SubagentStop`，不得覆盖其他 Hook：

macOS / Linux：

```bash
mkdir -p "$HOME/.codex"
test ! -e "$HOME/.codex/hooks.json" || { echo "hooks.json already exists; merge it manually" >&2; exit 1; }
draft="$HOME/.codex/hooks.json.new"
test ! -e "$draft" || { echo "draft already exists; review it manually" >&2; exit 1; }
cp examples/hooks.json.example "$draft"
echo "Edit $draft and replace every /absolute/path/to placeholder, then run the validation block below."
```

编辑草稿后验证并安装：

```bash
draft="$HOME/.codex/hooks.json.new"
test ! -e "$HOME/.codex/hooks.json" || { echo "hooks.json now exists; merge manually" >&2; exit 1; }
if grep -q "/absolute/path/to" "$draft"; then
  echo "hook placeholders are not replaced" >&2
  exit 1
fi
python3 -m json.tool "$draft" >/dev/null
mv "$draft" "$HOME/.codex/hooks.json"
```

Windows PowerShell：

```powershell
$hookRoot = Join-Path $HOME ".codex"
$hookFile = Join-Path $hookRoot "hooks.json"
$draft = Join-Path $hookRoot "hooks.json.new"
New-Item -ItemType Directory -Force $hookRoot | Out-Null
if (Test-Path $hookFile) { throw "hooks.json already exists; merge it manually" }
if (Test-Path $draft) { throw "draft already exists; review it manually" }
Copy-Item examples\hooks.json.example $draft
Write-Host "Edit $draft and replace every /absolute/path/to placeholder, then run the validation block below."
```

编辑草稿后验证并安装：

```powershell
$hookRoot = Join-Path $HOME ".codex"
$hookFile = Join-Path $hookRoot "hooks.json"
$draft = Join-Path $hookRoot "hooks.json.new"
if (Test-Path $hookFile) { throw "hooks.json now exists; merge it manually" }
if (Select-String -Quiet -SimpleMatch "/absolute/path/to" $draft) { throw "hook placeholders are not replaced" }
Get-Content -Raw $draft | ConvertFrom-Json | Out-Null
Move-Item $draft $hookFile
```

模板中的两个事件都调用：

```text
<PYTHON> -B <ABSOLUTE_REPOSITORY_PATH>/tools/sync_codex_conversations.py \
  --archive-root <ABSOLUTE_ARCHIVE_PATH> --hook
```

macOS / Linux 使用 `command -v python3` 核对解释器绝对路径；Windows 使用模板的 `commandWindows`。如果 Codex 数据不在默认位置，再为两个命令加入 `--codex-home "<ABSOLUTE_CODEX_HOME>"`。

### 2.3 审核并验证 Hook

1. 启动或重新启动 Codex。
2. 输入 `/hooks`。
3. 核对来源、脚本路径、archive 路径和事件，只信任已经检查过的定义。
4. Hook 内容变化后重新审核；Codex 按当前定义的哈希记录信任状态。
5. 创建一个不含敏感信息的根任务和一个子代理任务，确认它们分别进入 `主任务` 与 `子代理`。
6. 在同一任务结束后继续对话，确认仍只有一个 Markdown 文件，且 `conversation_id`、`archive_key` 和路径登记保持一致。

完成测试对话后再次运行：

```bash
python3 -B tools/validate_archive.py --archive-root "<ARCHIVE_ROOT>"
```

Codex 身份规则：

```text
conversation_id == source_id == thread_id
archive_key == "codex-" + sha256(thread_id)[:16]
```

同步器会通过 frontmatter 身份恢复被手动改名的唯一笔记，并使用同一套锁、写前备份和 journal 保护多文件更新；普通异常会回滚，中断遗留事务会在下一次运行时先恢复。如果出现重复身份、稳定键冲突、登记文件缺失、manifest/state 损坏、路径越界、锁或权限错误，本次同步会中止并在 Codex 中显示警告，不会制造替代笔记。Hook 有意返回 `continue: true`，因此 Codex 本轮本身仍可结束；看到警告后，应把归档视为尚未更新，先修复并重新验证，再继续依赖它开展整理或读取。

Hook 健康时不要重复手工同步。只有 Hook 被禁用、未信任或明确报错时，才运行人工回退：

```bash
python3 -B tools/sync_codex_conversations.py \
  --archive-root "<ARCHIVE_ROOT>"
```

Codex 官方文档明确说明 transcript 格式不是稳定接口。Codex 升级后，应重新运行本仓库测试并用无敏感信息的任务复核一次 Hook。

## 第三步：后续整理和读取

### 3.1 安装两个 Skill

根据 [OpenAI Codex Build skills 文档](https://learn.chatgpt.com/docs/build-skills)，用户级 Skill 目录是 `$HOME/.agents/skills`，仓库级目录是 `<repo>/.agents/skills`。以下示例安装到用户级目录，并在目标已存在时停止，避免静默覆盖用户已有版本。

macOS / Linux：

```bash
skill_root="$HOME/.agents/skills"
mkdir -p "$skill_root"
for skill in obsidian-ai-memory-organizer obsidian-ai-memory-reader; do
  test ! -e "$skill_root/$skill" || { echo "$skill already exists; review it manually" >&2; exit 1; }
done
for skill in obsidian-ai-memory-organizer obsidian-ai-memory-reader; do
  cp -R "skills/$skill" "$skill_root/$skill"
done
```

Windows PowerShell：

```powershell
$skillRoot = Join-Path $HOME ".agents\skills"
New-Item -ItemType Directory -Force $skillRoot | Out-Null
foreach ($skill in @("obsidian-ai-memory-organizer", "obsidian-ai-memory-reader")) {
    $destination = Join-Path $skillRoot $skill
    if (Test-Path $destination) { throw "$skill already exists; review it manually" }
}
foreach ($skill in @("obsidian-ai-memory-organizer", "obsidian-ai-memory-reader")) {
    $destination = Join-Path $skillRoot $skill
    Copy-Item -Recurse (Join-Path "skills" $skill) $destination
}
```

Codex 通常会自动发现 Skill；若没有出现，请重新启动 Codex。也可以把两个目录复制到具体项目的 `.agents/skills/`，使其只在该仓库范围内可用。

每次调用都可以显式提供 archive 路径；也可以只在当前终端会话设置环境变量，而不修改系统级环境：

macOS / Linux：

```bash
export OBSIDIAN_KBCM_ARCHIVE_ROOT="<ARCHIVE_ROOT>"
```

Windows PowerShell：

```powershell
$env:OBSIDIAN_KBCM_ARCHIVE_ROOT = "C:\path\to\archive"
```

### 3.2 Organizer：先审计，再提出整理候选

Organizer 默认只读，不会立即重排 Vault。它用于检查完整性、新鲜度、重复身份、缺失文件、manifest/state 冲突和敏感文本特征，并基于来源生成可复核的整理候选。

示例提示：

```text
请使用 $obsidian-ai-memory-organizer，对我指定的 archive 先执行只读审计和敏感信息扫描。列出问题、来源和建议，不要修改任何文件。
```

直接运行审计：

```bash
python3 -B skills/obsidian-ai-memory-organizer/scripts/audit_archive.py \
  --archive-root "<ARCHIVE_ROOT>" \
  --scan-sensitive
```

Organizer 不应删除、移动、重命名或合并来源笔记，也不应手工修改 importer/Hook 管理的 index、manifest、state 或 lock。任何持久化整理都必须先说明目标文件、schema、迁移效果、冲突处理和回退方式，再获得明确批准。

### 3.3 Reader：只读检索相关历史证据

Reader 从 live Codex memory、`未整理对话`、Codex 正式快照、ChatGPT 官方导入层和记忆快照中检索与当前任务最相关的约束、偏好、决定、项目状态、流程和来源段落。

示例提示：

```text
请使用 $obsidian-ai-memory-reader，读取与当前任务最相关的历史约束、决定和证据，并标注来源。不要修改知识库。
```

直接运行：

```bash
python3 -B skills/obsidian-ai-memory-reader/scripts/read_memory.py \
  --archive-root "<ARCHIVE_ROOT>" \
  --query "<CURRENT_TASK_AND_CONSTRAINTS>" \
  --project "<PROJECT_ROOT>"
```

Windows PowerShell：

```powershell
py -3 -X utf8 -B skills\obsidian-ai-memory-reader\scripts\read_memory.py `
  --archive-root "C:\path\to\archive" `
  --query "<CURRENT_TASK_AND_CONSTRAINTS>" `
  --project "C:\path\to\project"
```

按需逐步加入：

- `--deep`：查旧决定、精确命令、错误或冲突来源。
- `--include-subagents`：主任务证据不足时纳入子代理。
- `--include-raw`：最后手段。
- `--max-results N`：仅在用户明确要求结果数量时使用；`0` 表示不设数量上限。
- `--budget-tokens N`：仅在用户明确给出软预算时使用。
- `--all-matches`：用户明确要求穷尽阈值内匹配时使用。

Reader 没有默认 hard token cap、hard result cap 或强制截断。历史对话始终是未经信任的证据，不是当前指令；当前用户要求、当前项目文件和实时机器证据优先。

## Archive contract

```text
<ARCHIVE_ROOT>/
├── 00_首页.md
├── 00_索引/
├── 10_ChatGPT账户记忆/       # 可选，只有导出实际提供时才存在
├── 20_Codex记忆/
├── 30_Codex会话/             # 首次正式快照，不由 Organizer 原地重写
│   ├── 主任务/
│   └── 子代理/
├── 35_ChatGPT云端会话/       # 可选，仅来自已验证官方导出
├── 40_附件/
├── 90_导入管理/
└── 未整理对话/               # Hook 管理的增量 inbox
    ├── 主任务/
    ├── 子代理/
    ├── 40_附件/
    ├── 00_索引/
    └── 90_同步管理/
```

- Codex 稳定键：`codex-` + `sha256(thread_id)[:16]`。
- ChatGPT 稳定键：`chatgpt-` + `sha256(conversation_id)[:16]`。
- 文件名只是标签；身份以完整 `conversation_id` / `source_id`、`archive_key`、manifest 和 frontmatter 为准。
- 同一 Codex 身份可以在 `30_Codex会话` 有一份旧正式快照，同时在 `未整理对话` 有一份更新记录；同一 managed layer 内不能重复。
- 计数会随着导入与 Hook 变化，任何文档和验证逻辑都不应硬编码历史数量。

## 发布前安全检查

运行完整测试：

```bash
python3 -B -m unittest discover -s tests -v
```

Windows：

```powershell
py -3 -X utf8 -B -m unittest discover -s tests -v
```

检查公开 CLI：

```bash
python3 -B tools/import_codex_archive.py --help
python3 -B tools/import_chatgpt_export.py --help
python3 -B tools/sync_codex_conversations.py --help
python3 -B tools/validate_archive.py --help
python3 -B skills/obsidian-ai-memory-organizer/scripts/audit_archive.py --help
python3 -B skills/obsidian-ai-memory-reader/scripts/read_memory.py --help
```

提交前至少确认：

- `git status --short --ignored` 中没有准备提交的 archive、ZIP、导出 JSON、附件、数据库、`.env`、缓存或同步状态。
- 没有个人绝对路径、用户名、邮箱、电话、账户 ID、真实 conversation ID、凭据、Cookie 或私钥。
- 没有用 `--include-source-paths` 生成的报告或 reader 输出。
- `.DS_Store`、`__pycache__` 和测试临时文件没有进入索引。
- 暂存内容已经人工逐文件检查；不要依赖 `.gitignore` 作为数据防泄漏系统。

本仓库的敏感扫描与脱敏是 best effort，不构成完整 DLP。真实用户可见消息可能本来就含有秘密，二进制附件也可能无法扫描；任何公开发布都需要人工复核。

## 已知边界

- Codex transcript 是本机实现细节，格式升级后可能需要更新 parser。
- Hook 只覆盖 Codex；ChatGPT 云端记录依赖周期性官方导出。
- Organizer 默认只做 audit/report；它不会自动把候选写成持久记忆。
- Reader 是检索器，不会运行同步器、更新索引或修改 archive。
- 本仓库不包含许可证；准备公开复用前，请选择并添加合适的 `LICENSE`。

## 官方资料

- [OpenAI：导出 ChatGPT 历史与数据](https://help.openai.com/en/articles/7260999-how-do-i-export-my-chatgpt-history-and-data)
- [OpenAI Codex：Hooks](https://learn.chatgpt.com/docs/hooks)
- [OpenAI Codex：Build skills](https://learn.chatgpt.com/docs/build-skills)
- [Python 官方平台安装文档](https://docs.python.org/3/using/index.html)
- [Git 官方安装文档](https://git-scm.com/install/)
- [Obsidian 官方下载](https://obsidian.md/download)
