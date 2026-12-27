# agy-to-omp

把 **Google Antigravity (agy)** 的本地会话无损转换成 **oh-my-pi (omp)** 原生 v3 会话的工具，并作为一个 **MCP (Model Context Protocol) stdio server** 提供给 OMP 或其他 MCP 客户端使用。

- 单文件 Python 脚本，只用标准库，零第三方依赖
- 离线运行：不调用任何大模型/API，不联网
- 无损：原始 transcript、AGY 内部任务日志、step 输出都归档在目标会话内，可通过 `local://antigravity-archive/...` 访问
- 智能转换：工具调用/结果转换为 OMP 原生工具格式，计划还原为 OMP 原生 plan 模式，压缩点转换为清理后的 OMP compaction，不暴露 AGY 内部机制
- 支持把一个 AGY 基础会话和它的续集会话按时间顺序合并成一个完整 OMP 会话

---

## 这个 MCP 的意图（Why this MCP）

Antigravity 的会话并不是简单的聊天记录：

- 工具名是 AGY 自己的（如 `read_file`、`run_command`、`edit_file`、`update_steps`、`manage_task`、`update_focus`、`enter_plan_mode`、`exit_plan_mode` 等），参数和结果格式与 OMP 不同；
- 包含 AGY 内部的 plan review 流程、状态报告、内部子代理定义和后台任务管理指令；
- 包含 AGY 自己的 compaction checkpoint（带有 “Resuming from a compaction”、“Conversation Logs”、`brain/<id>/.system_generated/...` 等内部样板和路径）；
- 后台任务/子代理的完成结果通过 AGY 特定的系统消息（如 `[Message] ... sender=.../task-N ...`）注入。

如果把 AGY 会话直接原样翻译成 OMP `.jsonl`，通常会遇到：

1. OMP 中出现未知工具名、错位的 toolCall/toolResult 配对，或无法识别的 details 格式；
2. 打开会话后满屏都是 AGY 内部做法（plan review 提示词、内部工具调用、任务日志路径等），干扰阅读和续写；
3. plan 模式无法按 OMP 原生机制恢复，压缩点也不是合法的 OMP compaction；
4. 续跑时模型上下文可能残缺，或把不该出现的内部信息发送给模型。

`agy-to-omp` 把这些问题集中解决：它读取本机 Antigravity 数据，生成一个**全新的、OMP 原生可加载的** v3 会话，同时把原始信息完整保留在隐藏条目和归档目录中。它作为 MCP 工具暴露给 OMP，让 agent 可以：

1. `list_agy_sessions`：列出本机 Antigravity 会话；
2. `agy_to_omp`：把一个或多个 AGY 会话转换成一个完整 OMP 会话，返回新 session ID、路径、统计、校验结果和恢复命令。

---

## 功能概览

| AGY 内容 | 转换后的 OMP 形式 |
| --- | --- |
| `read_file` | 原生 `read`（raw 文本 + `details.displayContent`、`startLine`、`lineNumbers`、meta） |
| `run_command` | 原生 `bash`（退出码、`(no output, exit code 0)`、`[exit code N]`、后台任务 notice） |
| `edit_file` | 原生 `edit`（`@@:open` / `@@:find` / `@@:rep` hunk 格式） |
| `write_file` | 原生 `write`（`Successfully wrote N bytes to ...`） |
| `update_steps` | 原生 `todo`（`op: init` + `phases` details，恢复后 todo 状态正确） |
| `search_web` | 原生 `web_search` |
| `ask_question` | 原生 `ask`（把 AGY 的问题转成 OMP HTML form，并回填 `User answers:`） |
| `invoke_subagent` / 子代理报告 | 原生 `task` spawn 结果 + OMP `async-result` |
| `enter_plan_mode` / `exit_plan_mode` | 隐藏内部调用；生成 OMP 原生 `mode_change`；plan 文本写入会话 `local/plan-XX-*.md`，最终 `mode_change` 带 `approvedPlanFilePath`，OMP 下一轮自动注入 approved plan |
| `update_focus` / `manage_task` / `define_subagent` / `run_workflow` / `schedule` | 隐藏为 `custom` 条目（`antigravity-internal`），不进模型上下文、不在 transcript 显示，原文仍保存在会话文件里 |
| plan review / plan mode 内部系统指令 | 隐藏为 `custom` 条目，不暴露给模型或 UI |
| 后台任务完成 / 取消 / 仍在运行 / 重启通知 | OMP `async-result` 或 `background-notice` `custom_message` |
| `CHECKPOINT`（AGY compaction） | 清理后的 OMP `compaction` 条目（去掉 AGY preamble、Conversation Logs、subagent/background 指令、截断提示） |
| AGY `brain/<id>/.system_generated/{steps,tasks}`、`.user_uploaded`、附件 | 复制到会话 `local/antigravity-archive/`，文本引用改写为 `local://antigravity-archive/...` |
| 历史图片 | 写入 OMP blob store（`~/.omp/agent/blobs`），以原生 image content block 嵌入 |
| PDF 等非图片附件 | 归档到 `local://antigravity-archive/media/` 并在内容中保留链接 |
| 多个连续的 AGY 会话 | 按传入顺序合并成同一个时间线（基础会话 + 续集） |

额外保证：

- 每个可见 `toolCall` 都有唯一配对、顺序正确的 `toolResult`，避免严格 LLM provider 拒绝会话；
- 转换完成后进行静态校验（配对、顺序、compaction 清理、可见内容内部路径泄漏、plan 文件存在等），结果写入返回 JSON 的 `validation_errors`；
- 不修改 AGY 原始数据，不修改已有 OMP 会话；每次转换创建一个新 session UUID。

---

## 环境要求

- **Python 3.10+**（无需安装任何 pip 包）
- 本机有 Antigravity 本地会话数据（默认 `~/.gemini/antigravity`）
- **oh-my-pi (omp)** 19.6.1+（转换目标，使用 OMP 原生 v3 `.jsonl` 会话格式）
- 目标 OMP agent 目录默认 `~/.omp/agent`，可用 `PI_CODING_AGENT_DIR` 或 `OMP_PROFILE` / `PI_PROFILE` 覆盖
- 源 AGY 数据目录默认 `~/.gemini/antigravity`（回退 `~/.gemini/antigravity-cli`），可用 `AGY_DATA_DIR` 覆盖

Windows / macOS / Linux 均可运行。

---

## 安装

### 1. 获取脚本

```bash
git clone https://github.com/<owner>/agy-to-omp.git
cd agy-to-omp
```

或者只下载 `agy_to_omp_mcp.py`（单文件即可运行，不需要额外安装依赖）。

### 2. 注册到 OMP（推荐）

```bash
python agy_to_omp_mcp.py install-mcp
```

它会：

- 自动使用当前 Python 解释器的绝对路径；
- 更新 OMP 用户级 MCP 配置：
  - 默认：`~/.omp/agent/mcp.json`（Windows：`C:\Users\<user>\.omp\agent\mcp.json`）
  - 设置了 `PI_CODING_AGENT_DIR` 时：`$PI_CODING_AGENT_DIR/mcp.json`
  - 设置了 `OMP_PROFILE` / `PI_PROFILE` 时：`~/.omp/profiles/<profile>/agent/mcp.json`
- 保留已有的其他 MCP server 配置；
- 写入 `agy-to-omp` 条目，并设置 `timeout: 300000`（毫秒，避免大会话转换超过默认 MCP 超时）。

也可以显式指定作用域：

```bash
python agy_to_omp_mcp.py install-mcp --scope user
python agy_to_omp_mcp.py install-mcp --scope project --project-dir .
```

项目级 scope 写入 `<project>/.omp/mcp.json`。

卸载：

```bash
python agy_to_omp_mcp.py uninstall-mcp --scope user
python agy_to_omp_mcp.py uninstall-mcp --scope project --project-dir .
```

### 3. 重启 OMP

MCP server 列表在 OMP 启动时加载。关闭并重新打开 OMP（或新建 OMP 进程）后，agent 即可使用 `list_agy_sessions` 和 `agy_to_omp`。

可选验证：

```bash
python agy_to_omp_mcp.py list --limit 5
```

然后在 OMP 里对 agent 说：

> 用 `list_agy_sessions` 列出我的 Antigravity 会话。

### 手动配置 OMP

编辑 `~/.omp/agent/mcp.json`（或项目级 `.omp/mcp.json`）：

```json
{
  "$schema": "https://raw.githubusercontent.com/can1357/oh-my-pi/main/packages/coding-agent/src/config/mcp-schema.json",
  "mcpServers": {
    "agy-to-omp": {
      "type": "stdio",
      "command": "python",
      "args": ["/absolute/path/to/agy_to_omp_mcp.py"],
      "enabled": true,
      "timeout": 300000
    }
  }
}
```

说明：

- Windows 上 `command` 建议写 `"python"` 或 Python 解释器绝对路径（例如 `"C:/Python312/python.exe"`，JSON 中可用正斜杠或双反斜杠）；如果系统没有 `python3` 命令，不要写 `python3`。
- macOS / Linux 通常写 `"python3"`。
- `args` 中脚本路径必须是绝对路径（`install-mcp` 会自动填写）。
- `timeout` 单位为毫秒；大会话建议保留 `300000`。

### 在其他 MCP 客户端中使用

任何支持 stdio MCP 的客户端都可以配置为运行：

```json
{
  "mcpServers": {
    "agy-to-omp": {
      "command": "python",
      "args": ["/absolute/path/to/agy_to_omp_mcp.py"]
    }
  }
}
```

无参数启动时脚本默认就是 MCP stdio server（换行分隔 JSON，同时兼容 `Content-Length` framing）。

---

## 使用方法

### 方式一：通过 MCP 在 OMP 中使用（推荐）

#### 工具 1：`list_agy_sessions`

列出本机 Antigravity 会话（按最后修改时间倒序）。

参数（全部可选）：

| 参数 | 类型 | 说明 |
| --- | --- | --- |
| `limit` | integer (1–200，默认 20) | 返回数量上限 |
| `query` | string | 按 conversation ID / title / preview 做大小写不敏感子串过滤 |
| `cwd` | string | 按 AGY 会话 workspace 目录过滤 |
| `agy_dir` | string | 自定义 Antigravity 数据目录 |

返回 JSON 示例：

```json
{
  "count": 2,
  "sessions": [
    {
      "conversation_id": "11111111-2222-3333-4444-555555555555",
      "title": "Example Project",
      "preview": "Working on the example task...",
      "step_count": 128,
      "last_modified_time": "2026-01-01 12:00:00",
      "workspace": "/path/to/project",
      "parent_conversation_id": "",
      "has_transcript": true,
      "transcript_format": "full",
      "transcript_path": "/home/user/.gemini/antigravity/brain/11111111-2222-3333-4444-555555555555/.system_generated/logs/transcript_full.jsonl"
    }
  ]
}
```

#### 工具 2：`agy_to_omp`

把一个或多个 AGY 会话转换成一个完整 OMP 会话。

参数：

| 参数 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `sessions` | string 或 string[] | 是 | AGY conversation ID、ID 前缀、title 子串，或 `"latest"`；传数组时按数组顺序合并（用于基础会话 + 续集） |
| `title` | string | 否 | 新 OMP 会话标题；不传则使用 AGY 原会话标题 |
| `target_cwd` | string | 否 | 新 OMP 会话的 workspace 目录；不传则使用 AGY 源 workspace |
| `agy_dir` | string | 否 | 自定义 Antigravity 数据目录 |

在 OMP 中的自然语言请求示例：

> 请调用 `agy_to_omp`，把 Antigravity 会话 `11111111` 转成 OMP，标题设为 `Imported Session`。

合并两个连续会话的示例参数：

```json
{
  "sessions": [
    "11111111-2222-3333-4444-555555555555",
    "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
  ],
  "title": "Merged Session"
}
```

返回 JSON 字段（示例）：

```json
{
  "status": "ok",
  "mode": "lossless-native-v2",
  "source_id": "11111111-2222-3333-4444-555555555555",
  "source_ids": ["11111111-2222-3333-4444-555555555555", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"],
  "source_title": "Example Project",
  "source_sessions": [{"id": "11111111-2222-3333-4444-555555555555", "title": "Example Project"}],
  "omp_session_id": "00000000-0000-4000-8000-000000000000",
  "omp_session_path": "/home/user/.omp/agent/sessions/--path-to-project--/2026-01-01T00-00-00-000Z_00000000-0000-4000-8000-000000000000.jsonl",
  "artifact_dir": "/home/user/.omp/agent/sessions/--path-to-project--/2026-01-01T00-00-00-000Z_00000000-0000-4000-8000-000000000000",
  "cwd": "/path/to/project",
  "title": "Merged Session",
  "model": "<detected-omp-default-model-or-null>",
  "session_bytes": 12345678,
  "entries": 1024,
  "counts": { "...": "..." },
  "plans": [{"file": "plan-01-example-plan.md", "url": "local://plan-01-example-plan.md", "bytes": 2048}],
  "validation_errors": [],
  "warnings": [],
  "resume_command": "cd \"/path/to/project\" && omp -r 00000000-0000-4000-8000-000000000000"
}
```

拿到 `omp_session_id` 后，用返回的 `resume_command` 恢复：

```bash
cd "/path/to/project"
omp -r 00000000-0000-4000-8000-000000000000
```

如果 `validation_errors` 非空，建议查看返回的 warnings；文件通常已生成，但某些内容可能需要人工检查。

### 方式二：命令行 CLI

```bash
# 列出 AGY 会话（人类可读）
python agy_to_omp_mcp.py list --limit 10

# JSON 输出
python agy_to_omp_mcp.py list --limit 10 --json

# 转换单个会话
python agy_to_omp_mcp.py convert 11111111 --title "Imported Session"

# 合并基础会话和续集（按时间顺序传入多个 selector）
python agy_to_omp_mcp.py convert 11111111 aaaaaaaa --title "Merged Session"

# 转换并指定目标工作目录
python agy_to_omp_mcp.py convert latest --title "My Import" --target-cwd "/path/to/project"

# 直接启动 MCP server（无参数时默认也是它）
python agy_to_omp_mcp.py mcp
```

Selector 支持：

- 完整 conversation ID：`11111111-2222-3333-4444-555555555555`
- ID 前缀：`11111111`
- title 子串：`Example Project`
- `latest`：最新（非子会话）的 AGY 会话

---

## 转换规则详解

### 1. 工具调用/结果映射

- `read_file` → `read`
  - range read 会把 `:Start-End` 拼到 `path` selector 上；
  - 结果去掉 AGY 的 `Showing lines ... of ...`、行号前缀，变成 raw 文本；
  - `details.displayContent` 带 `text`、`startLine`、`lineNumbers`，并带 `meta.source` 路径；
  - 被字节截断的 partial read 在内容末尾加说明。
- `run_command` → `bash`
  - `Command exited with code N` 解析为 OMP content，非零退出追加 `[exit code N]`；
  - `No output from the command.` 转成 `(no output, exit code 0)`；
  - `Tool is running as a background task ...` 转成 OMP 风格 `[backgrounded as task-N; result arrives as follow-up; never poll]` + `details.async`；
  - 被 AGY 截断的预览去掉 AGY 提示，并附上 `local://antigravity-archive/steps/<N>/output.txt` 链接；
  - AGY 命令中引用的内部日志路径会改写到 `local://antigravity-archive/...`。
- `edit_file` → `edit`
  - `Target/Replacement` 或 `Edits` 列表转成 OMP `input` 格式：
    ```
    @@:open <path>
    @@:find
    <old>
    @@:rep
    <new>
    ```
- `write_file` → `write`，结果改写为 `Successfully wrote N bytes to <path>`。
- `update_steps` → `todo`
  - 调用参数为 `op: "init"` + 标题列表；
  - 结果的 `details` 包含 `{op: "init", phases: [{name: "Tasks", tasks: [{content, status}]}], storage: "session"}`，OMP 恢复会话时能正确显示 todo 状态。
- `search_web` → `web_search`，去掉 AGY 的搜索前言，保留摘要与引用。
- `ask_question` → `ask`，把 AGY 的问题/选项构造成 HTML form，结果转成 OMP 的 `User answers:\n{...}`。
- `invoke_subagent` → `task`（spawn 结果），子代理后续消息转成 OMP `async-result`。
- 未知 AGY 工具按外部工具名原样保留（带清理后的结果）。

### 2. 隐藏 AGY 内部机制（不暴露但无损）

以下内容不作为可见消息/模型上下文出现，但会作为隐藏 `custom` 条目保留在 `.jsonl` 中，原始 transcript 也完整归档：

- `update_focus`
- `manage_task`
- `define_subagent`
- `run_workflow`
- `schedule`
- `enter_plan_mode` / `exit_plan_mode` 的原始调用与计划审查状态报告
- AGY 系统消息：`[plan review due]`、`[plan review]`、`Plan mode is off: ...`

这些条目的 `customType` 是 `antigravity-internal`，`data.kind` 标识类型（`tool`、`plan-enter`、`plan-exit`、`system-message` 等）。

### 3. 计划（Plan）→ OMP 原生 plan 模式

- 每次 `enter_plan_mode` 成功结果 → 一个 OMP `mode_change`（`mode: "plan"`）；
- 每次 `exit_plan_mode` 的 `plan` 文本 → 写入会话 `local/plan-<序号>-<slug>.md`，同时生成 `mode_change`（`mode: "none"`，`data.approvedPlanFilePath: "local://plan-..."`）；
- OMP 恢复会话时，构造器从后往前找到最新的 approved plan；下一次 prompt 时自动注入 OMP 原生 `plan-mode-reference`（display=false）。

AGY 的 plan review 状态报告和内部 `<plan>` 系统注入不会进入可见 transcript 或模型上下文；原始内容保存在 `antigravity-archive/sources/.../transcript_full.jsonl` 和隐藏 `custom` 条目中。

### 4. Compaction / Checkpoint

AGY 的 `CHECKPOINT` 转成 OMP `compaction` 条目：

- 去掉 `Resuming from a compaction ... This summary was generated at ...` 前言；
- 只保留 `<summary>...</summary>` 内部（或去掉 `# Conversation Logs` / `# Subagents` / `# Running Background Tasks` 段）；
- 去掉 `<truncated N bytes>` / `NOTE: The output was truncated ...` 等内部阅读提示；
- 把 summary 中提到的 AGY 工具名替换为 OMP 工具名；
- `firstKeptEntryId` 设置为 compaction 条目自身 id（OMP 上下文构建器会从该 compaction 之后的条目开始构建当前上下文，符合 AGY checkpoint 语义）。

不会调用 LLM 做新的 compact；只保留源会话已有的 checkpoint 边界。

### 5. 系统消息 → OMP async-result / background-notice

- `Task id ".../task-N" finished with result:` → `custom_message`（`customType: "async-result"`，content 为 OMP `<system-notice>Background job task-N has completed...` 风格，details 含 job id/type/status/exitCode）；
- `was canceled` → `async-result`（status: canceled）；
- `Background command is still running after Ns: ...` → `background-notice`；
- 子代理报告（sender 为 conversation UUID）→ `async-result`，并把 `invoke_subagent` 结果中的 `conversationId` 映射为子代理名；
- server restart 通知 → `background-notice`；
- 无论哪种，AGY 内部 `file:///.../.system_generated/...` 路径都会改写为 `local://antigravity-archive/...`。

### 6. 无损归档

每个新会话都会创建一个 artifact 目录（与会话文件同 stem）：

```
<encoded-cwd>/
  <timestamp>_<session-uuid>.jsonl
  <timestamp>_<session-uuid>/
    local/
      plan-01-....md
      plan-02-....md
      antigravity-archive/
        manifest.json
        sources/
          <conversation-id>/
            transcript_full.jsonl
            transcript.jsonl
        steps/
          <step-index>/output.txt
        tasks/
          task-<N>.log
        media/
          ...（PDF/非图片附件、用户上传媒体）
```

- `manifest.json` 记录源会话、目标会话、统计、校验结果、plan 列表、归档文件列表；
- `local://antigravity-archive/...` 是 OMP local protocol 路径，可在 OMP 的 `read` 工具中读取（支持嵌套路径）；
- 原始 AGY 数据不会被修改。

### 7. 多会话合并（续集）

Antigravity 在上下文/服务中断后有时会生成新的会话，其 `transcript_full.jsonl` 从新 step 继续，不包含之前的历史。`agy_to_omp` 支持传入多个 selector，按传入顺序拼接 steps（每个源会话的 timeline、timestamps、archive 都保留），生成一个从最早历史到最新进度的完整 OMP 会话。

示例：

```json
{
  "sessions": [
    "11111111-2222-3333-4444-555555555555",
    "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
  ],
  "title": "Merged Session"
}
```

### 8. 媒体处理

- 图片（`image/png`、`image/jpeg`、`image/webp`、`image/gif`、`image/bmp`）：写入 `<agent_dir>/blobs/<sha256>`，以 OMP 原生 `{"type":"image","data":"blob:sha256:<hash>","mimeType":...}` 嵌入 toolResult/user message；相同图片去重；
- 非图片（PDF 等）：复制到 `local/antigravity-archive/media/`，内容中保留 `[Attachment: <mime>; local://antigravity-archive/media/<name>]` 链接；
- 文件不存在时记录 `[Attachment unavailable: <mime>]` 并计入 `media_missing`。

---

## 数据来源与自动检测

- AGY 数据目录：`$AGY_DATA_DIR` → `~/.gemini/antigravity` → `~/.gemini/antigravity-cli`；
- 会话摘要：`<agy_dir>/conversation_summaries.db` 的 `conversation_summaries` 表（用于 `list_agy_sessions` 和按 title/ID 查找）；
- 会话转录：`<agy_dir>/brain/<conversation_id>/.system_generated/logs/transcript_full.jsonl`（优先），否则回退 `transcript.jsonl`；
- 目标 OMP agent dir：`$PI_CODING_AGENT_DIR` → profile（`OMP_PROFILE` / `PI_PROFILE`）→ `~/.omp/agent`；
- OMP sessions 目录：`<agent_dir>/sessions/<encoded-cwd>/`；
- OMP blobs：`<agent_dir>/blobs/`；
- 目标会话默认模型检测顺序：
  1. `<agent_dir>/config.yml` 中的 `modelRoles.default`（解析时去掉 thinking level 后缀）；
  2. 环境变量 `OMP_MODEL` / `OMP_DEFAULT_MODEL`；
  3. `<agent_dir>/sessions` 中已有会话最近记录的 `model_change`；
  4. 都检测不到时不写 `model_change`，由 OMP 恢复时使用它自己的当前默认模型。
- Windows 上会规范化 cwd 的盘符大小写，并优先复用已有 OMP 会话记录的 cwd 字符串，避免因 `c:\...` vs `C:\...` 的字符串比较导致 OMP 拒绝 session 切换。

---

## 测试

```bash
python -m unittest discover -s tests -v
```

测试完全使用临时目录构造的假 AGY 数据（不读取真实 Antigravity 会话，也不会写入真实 OMP sessions 目录）：

- 通过 stdio JSON-RPC 启动 MCP server，验证 `initialize`、`tools/list`、`list_agy_sessions`、`agy_to_omp`；
- 验证工具映射（read/todo/bash）、plan 模式/plan 文件、compaction 清理、系统消息 async-result、503 错误清洗、隐藏内部条目、archive 文件复制、多会话合并；
- 验证 `install-mcp` / `uninstall-mcp` 对 OMP `mcp.json` 的读写；
- 验证 CLI `list --json` 与 `convert`。

---

## 已知限制与注意事项

- **不接管后台任务**：AGY 的后台命令和子代理不会在 OMP 中继续运行。转换出的会话末尾会附加一条 `session-migration-note` 提醒模型检查/重启任务；AGY 原始任务日志归档在 `local://antigravity-archive/tasks/`。
- **需要本地数据**：`agy_to_omp` 读取本机 AGY 数据目录下的文件；如果会话在另一台机器上，需要先拷贝对应 `brain/<id>` 目录（以及 `conversation_summaries.db`，或通过 `agy_dir` / `AGY_DATA_DIR` 指定路径）。
- **compact transcript fallback**：如果 `transcript_full.jsonl` 不存在，脚本会回退到 `transcript.jsonl`，但后者可能缺少原始工具结果细节，转换完整性会下降（manifest 中记录 `compactTranscript`）。
- **不做新的压缩**：不调用模型对内容做 compact；只保留 AGY 源会话已有的 checkpoint 边界并清理其样板文字。长会话的 OMP 上下文大小取决于 AGY 源会话最后的 checkpoint + 后续内容。
- **不调用网络/模型**：整个转换离线完成；MCP server 只读本地文件并写本地 OMP 会话。
- **不修改 AGY 数据**：不会改动 `conversation_summaries.db` 或 brain 文件；归档目录只是复制。
- **大会话超时**：转换大会话可能超过 OMP 默认 30 秒 MCP 超时，`install-mcp` 已设置 `timeout: 300000`；手动配置时请保留该字段。
- **MCP 输出大小**：`agy_to_omp` 返回精简的统计 JSON（不包含完整会话内容），完整内容写入 OMP `.jsonl` 文件；如果客户端限制 tool output 大小，可改用 CLI `convert` 获取结果。
- **验证范围**：主要针对 OMP 19.6.1 的 v3 session schema 进行验证；未来 OMP 会话格式若变更，可能需要更新转换器。

---

## 隐私说明

- 本工具只在本地运行：读取本地 Antigravity 会话数据，写入本地 OMP 会话目录；不会上传数据、不访问网络、不调用模型 API。
- 仓库本身不包含任何真实会话内容、个人路径、账号名或模型配置；示例中的 session ID、标题、路径、UUID 均为虚构占位符。
- 转换产生的归档文件仅保存在本机 OMP session 目录下的 `local/antigravity-archive/`。

---

## License

MIT © 2026 agy-to-omp contributors
