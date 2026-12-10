---
name: agent-run-review
description: 记录和复盘 Raisa 模型适配任务中的 skill 激活、工具调用、步骤验证、返工与人工介入，生成单次运行报告及跨运行汇总。适用于要求记录本次适配、解释执行过程、比较插件版本或复盘中断任务。
---

# 记录与复盘 Agent 运行

使用本文件同目录的 `scripts/review.py`。先解析出其绝对路径，以下命令中 `$REVIEW` 指这个文件，`$CID` 是此次任务的会话 ID，可来自运行上下文或会话 URL。优先使用已知 ID。没有可靠的会话绑定时，请用户提供该会话的链接。通过会话名称或“最新一项”猜测会把别人的运行归入报告。

## 跟踪一次适配

1. 开工时执行 `python3 "$REVIEW" start --cid "$CID" --tag "$TAG" --expected operator-adapt --version 0.8.2-next`。版本按实际部署填写。已知目标插件 commit 时加 `--revision`。保存返回的 run ID。对同一任务重复执行会复用 run。若在同一会话**开始另一项任务**，加 `--new`。跨会话继续原任务时用 `--resume "$RUN"`。
2. 在重要步骤的真实开始和验证完成处记录步骤。对已知失败和重试也保留证据。一次尝试的开始、结果用同一个 `--attempt`，下一次尝试换标识。只登记观察到的动作。起服命令返回后还要用实际健康检查判定起服结果。

~~~bash
python3 "$REVIEW" step 2.0 start --cid "$CID" --attempt tsm-1
python3 "$REVIEW" step 2.0 fail --cid "$CID" --attempt tsm-1 --issue '就绪检查超时' --evidence 'serve 日志或事件 ID'
python3 "$REVIEW" step 2.0 human --cid "$CID" --attempt tsm-1 --issue '就绪检查超时' --fix '用户提供了正确的模型路径'
python3 "$REVIEW" step 2.0 start --cid "$CID" --attempt tsm-2
python3 "$REVIEW" step 2.0 pass --cid "$CID" --attempt tsm-2 --evidence '/v1/models 返回本次模型 ID'
~~~

3. 只把必要的现象、修法和证据引用写入记录，省略原始对话、密钥、完整命令和整段终端输出。已有本次 Benchmark 时，用同一个 `start` 命令追加 `--benchmark /实际路径/compare.json`。
4. 阶段完成、失败、中断后恢复或用户要求复盘时，执行 `python3 "$REVIEW" sync --cid "$CID"`，由脚本从 Agent Server 分页读取事件。若服务地址不同，指定用户环境中的 `--server`。会话 API 不可读时仍可执行 `python3 "$REVIEW" report --run "$RUN"`，并说明实际覆盖的数据源。

## 回看结果

双侧适配时，在各自的 `step` 命令都加 `--side nv` 或 `--side tsm`，使两端各自的首次尝试独立计数。跨两侧统一验证的步骤使用默认的 `shared`。视觉模型在 `start` 时加 `--model-type vlm`，在带图冒烟实际完成后记录 `step 2.1a pass --image-smoke --evidence <证据路径> --side tsm --attempt tsm-1`。大规模评测启动时按对应硬件核对此证据。

- `list` 显示会话和 run 的对应关系。生成报告后向用户提供 `summary.md` 和需要追溯时的 `timeline.jsonl` 路径。
- 解读时引用事件 ID、步骤编号或证据路径。工具成功率使用有明确成功或失败结果的调用作为分母。首次通过与重试使用显式 attempt。报告里的 unknown 表示证据不足。
- 输出“未先通过前置检查”前，区分已记录的前置失败与缺少前置记录。插件目前检查起服、大规模评测和 compare 三处关键前置条件。针对其他规则，可用时间线加实际产物复核。
- 用户要求优化插件或比较版本时，用 `python3 "$REVIEW" rollup` 汇总已绑定的运行。引用出现问题的 run、受影响步骤和修法；版本、模型、负载不一致时说明比较范围。
