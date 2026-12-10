# Agent Run Review

Raisa / OpenHands 独立插件，适用于截图中的 `flagos-model-adapt-next 0.8.2-next`。记录 Agent 可观察的执行事件，生成单次任务时间线及跨任务返工汇总。运行脚本使用 Python 3.9 或更高版本及标准库。自动 hooks 面向使用 POSIX shell 的 Sandbox。

## 安装或更新

在 Raisa 的 Plugins → 添加插件中，“来源”可填 `https://github.com/bhdtrrr/agent-run-review.git`，“引用”填 `v0.1.1`，“路径”留空。从 0.1.0 更新时，如果页面只有卸载和安装按钮，先卸载旧插件再安装这个版本。确认显示 0.1.1 后启用，并新开会话，让宿主重新加载 hooks。

本版本修复了部分 Raisa 环境中 hook 脚本路径变成 `/skills/agent-run-review/scripts/review.py` 的问题。宿主提供 `PLUGIN_ROOT` 或 `CLAUDE_PLUGIN_ROOT` 时使用该根目录；否则使用 `${OH_PERSISTENCE_DIR:-$HOME/.openhands}/plugins/installed/agent-run-review`。记录命令出错时，错误信息保留在本插件的 hook 诊断中，原工具可以继续执行。

### 从文件夹安装

Raisa 网页中的“来源”由当前 Sandbox 的安装服务读取。先把本机的 `agent-run-review.zip` 上传到同一个 Sandbox 的 `/workspace/`，再在该 Sandbox 的终端执行：

~~~bash
python3 -m zipfile -e /workspace/agent-run-review.zip /workspace/
ls /workspace/agent-run-review/.claude-plugin/plugin.json
~~~

看到清单文件后，打开 Plugins → 添加插件。“来源”填 `/workspace/agent-run-review`，“引用”和“路径”留空。安装、启用后打开新会话。也可以直接把完整插件目录复制到 Sandbox，保留隐藏的 `.claude-plugin` 文件夹，再填写实际的绝对路径。

首次使用可发送：

> 这次模型适配同时用 agent-run-review 记录。目标插件是 flagos-model-adapt-next 0.8.2-next。分别记录 NV、清微两侧的重试和人工修正，结束后给我执行报告和 Benchmark 路径。

## 数据从哪里来

| 来源 | 怎样采集 | 能回答的问题 |
|---|---|---|
| Raisa 会话事件 | `sync` 按会话分页读取事件，用事件 ID 去重 | 观测到哪些 skill 激活，工具调用及其执行结果 |
| 运行时 hooks | 在支持插件 hooks 的宿主上，SessionStart 建立运行，PreToolUse、PostToolUse 记下工具事件，Stop、SessionEnd 写报告并尝试同步会话事件 | 工具成功、失败、拒绝、未知。会话暂停或 API 暂时不可用时仍能从本地记录复盘 |
| 显式的步骤记录 | 记录开始、通过、失败、跳过及人工介入。一轮尝试用同一 attempt ID；重试换 ID | 分硬件的首次通过、重试、问题、修法、关键前置条件。来源显示为 manual，可由 Agent 或操作人执行 |
| 已识别的工作流命令 | 从独立的 Dagu 起服、compare 启动请求和 `adapt_gate.py verify --step` 的执行结果提取步骤编号 | 补充启动、验证证据。复杂 shell 组合和未登记的步骤可用显式记录补充 |

在新会话执行一次普通工具调用后，让 Agent “列出 agent-run-review 的运行，并报告工具记录来源”，即可核实当前宿主是否分发 hooks。若没有 hook 记录，可以让 Agent 按会话链接执行 `sync`。该模式依赖宿主保留的会话事件；实际部署未返回 skill 激活字段时，结果显示“未知”。在任务入口绑定预期 skill，才能把漏激活或证据不足的运行也纳入复盘。

## 输出位置

默认保存在执行插件的用户目录 `~/.agent-run-review/`，可用 `AGENT_RUN_REVIEW_HOME` 统一指定持久化目录。Raisa 在 Sandbox 运行时，文件也生成在 Sandbox 内。插件目录只放程序。运行数据使用 SQLite 事务写入。

| 文件 | 内容 |
|---|---|
| `runs/<run_id>/summary.md` 和 `summary.json` | 单次运行的覆盖范围、skill、工具指标、适配步骤、前置条件检查和关联的 Benchmark 路径 |
| `runs/<run_id>/timeline.jsonl` | 逐条事件的时间、会话、来源、标识、工具或步骤及结果 |
| `rollup.md` 和 `rollup.json` | 执行 `rollup` 后，按预期 skill、目标插件版本及 commit 汇总重复问题、涉及运行和修法 |

默认采集保存事件元数据。原始提示、工具参数全文和工具输出全文不会写入时间线。显式传入的 `--issue`、`--fix`、`--evidence` 按输入保存，建议填写简短描述和证据位置。

## 复盘已有会话

下面的命令从插件根目录执行。将 `CID` 和模型短名替换成实际值。

~~~bash
REVIEW="$PWD/skills/agent-run-review/scripts/review.py"
CID="实际会话ID"
RUN=$(python3 "$REVIEW" start --cid "$CID" --tag "模型短名" --expected operator-adapt --version 0.8.2-next)
python3 "$REVIEW" sync --cid "$CID"
python3 "$REVIEW" report --run "$RUN"
python3 "$REVIEW" rollup
~~~

默认 Agent Server 是 `http://localhost:8001`。可用 `--server` 或 `AGENT_RUN_REVIEW_SERVER` 指定当前已授权的 Agent Server。认证使用环境中的会话密钥；回环地址也支持 Sandbox 的本地会话密钥文件。已有该会话的完整 JSON 导出时可执行 `sync --cid "$CID" --file events.json`，支持事件数组及包含 `items` 或 `events` 的对象。导出文件要保留事件 ID 和时间戳。

Stop 表示一轮响应暂歇，后续消息默认延续同一 run。同一对话中开始另一项适配时用 `start --new` 划分时间窗口；换会话延续同一任务时用 `start --resume "$RUN"`。插件从首次登记的会话起点起回溯；若一个历史会话此前已包含多个任务，报告需要按实际任务边界复核。汇总收录已绑定适配信息或有步骤记录的运行。步骤记录的具体用法见[操作规程](skills/agent-run-review/SKILL.md)。

## 指标口径

- 工具成功率为成功次数除以成功加失败次数。缺少终态、终端软超时或缺少退出状态记为未知；拒绝单列。工具调用有 ID 时按 ID 配对。仅有匿名 hooks 时按工具统计观测数。可识别的复盘脚本调用从工具指标中剔除。
- 同一会话的工具指标优先采用成功同步的事件快照，其次采用 hooks。完整导出文件可以补充 hooks 遗漏的调用。报告标明快照截止时间和此后收到的 hook 事件数；再次同步可以刷新。时间线保留各个来源以供核对。设置 `AGENT_RUN_REVIEW_AUTO_SYNC=0` 可只自动记录 hooks，稍后手动同步。
- 关键前置条件以实际开始时已有的证据判断。已验证通过记为 `met`，已有明确失败证据记为 `violation`，证据缺失记为 `unknown`。当前检查起服前的预检、大规模评测前的版本锁及冒烟、compare 前的精度及性能产物。登记为 VLM 时增加对应硬件的带图冒烟检查。其余步骤保留时间线供复核。
- 同一步骤的 NV 与 TSM 尝试分别计数。同一次尝试上记录失败和人工介入时，相同问题在跨运行汇总中计一次；按步骤和相同问题描述归组。

本地自测命令为 `python3 -m unittest discover -s tests -v`。
