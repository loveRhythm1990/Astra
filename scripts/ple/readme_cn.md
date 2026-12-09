# 用 Astra 做本地 PLE 试跑

这是一个实验入口：用单任务 Host 跑 Astra 的共享智能体循环，不需要启动 Astra Server，也不需要数据库。OpenAI 兼容模型发出 Bash 工具调用。官方 PLE 任务桥在 Task 容器里执行这些调用，把用量转发给评测器，并负责 WebSocket 终态消息。Host 把 PLE 容器绑定为临时工作区，Bash 是唯一获准的工具。任务绑定和回执都走共享运行时的能力检查。

在开发机上构建二进制：

```sh
cargo build --locked -p astra-runtime --bin astra-ple --no-default-features --features ple-host
```

把 `PLE_REPO` 和 `ASTRA_REPO` 指到官方 PLE 检出目录和 Astra 工作树的绝对路径。在启动环境里设置 `MODEL_BASE_URL`、`MODEL_NAME` 和 `MODEL_API_KEY`。Base URL 要带上供应商的 API 前缀，通常是 `/v1`。本地服务如果接受任意客户端密钥，可以用一个占位值。

离线冒烟用脚本化模型跑真实循环和官方中继。它覆盖评测器的截止时间与取消，以及工具调用超过 40 轮的任务。

```sh
cd "$PLE_REPO"
uv run --with websockets env PYTHONPATH="$PLE_REPO/sample_submissions" \
  python "$ASTRA_REPO/scripts/ple/smoke.py"
```

```sh
cd "$PLE_REPO"
uv run --with websockets env \
  PYTHONPATH="$PLE_REPO/sample_submissions" \
  ASTRA_PLE_BIN="$ASTRA_REPO/target/debug/astra-ple" \
  python "$ASTRA_REPO/scripts/ple/serve.py"
```

公开题固定为 Division 26 电气规范和风荷载楼盖剪力，评测对象为 `astra-ple` 和官方 `pi-opus` 样例。先安装当前 PLE 检出目录要求的 Harbor 版本，并让两个 Harness 使用同一模型和原版验证器。将 `PLE_TASKS_DIR` 设为固定题包版本的 `tasks/` 路径。若使用配置过模型的 Pi 样例副本，将 `PI_OPUS_SUBMISSION` 指向该副本。在另一个终端运行评测器。

```sh
cd "$PLE_REPO"
uv run python eval/run.py --url ws://127.0.0.1:8765 --name astra-ple \
  --model "$MODEL_NAME" --tasks division-26-specifications,wind-diaphragm-shear \
  --tasks-dir "$PLE_TASKS_DIR" --trials 1 --no-export
uv run python eval/run.py "${PI_OPUS_SUBMISSION:-sample_submissions/pi-opus}" \
  --tasks division-26-specifications,wind-diaphragm-shear \
  --tasks-dir "$PLE_TASKS_DIR" --trials 1 --no-export
```

到运行目录里看 `results.json`、任务交付物和验证器结果。Runner 的 `--url` 模式适合本地调试。竞赛提交包仍须用合规模型通过 Kit，并且容器构建要可复现。

官方桥按 `limits.agent_timeout_sec` 里的剩余时间强制截止，并处理评测器取消。公开任务通常每个任务允许六小时。Astra 使用可续期的运行时回合切片，没有设置硬性回合上限。输出长度限制由所配置的模型和网关各自提供。

## 采集本地 trace

调试公开开发集时，在启动环境里设置 `ASTRA_PLE_TRACE_DIR`，仓库外会为每个任务保留一份私有 JSONL。竞赛测试集不要设置这个变量。Trace 包含：每次提交给模型的请求体、每次拿到的模型响应（含用量和结束原因）、Astra 阶段回执、工具调用，以及 PLE 中继返回的原始工具结果。序号和已用毫秒表示执行顺序。若已记录取消之后没有对应响应，说明没有收到完整的 API 响应。工具结果保留 PLE 的截断标记。

采集时省略传输头，并对配置的 API key 和中继凭据脱敏。Trace 仍保留任务数据和模型输出，应与本地评测产物放在一起。
