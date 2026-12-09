# Astra PLE 工作架构

本文描述当前仓库里已经接好的本地试跑。一条任务由官方评测协议、`scripts/ple/serve.py` 和 `astra-ple` 串起来。`astra-ple` 在进程内跑 Astra 的共享智能体循环。竞赛提交用的 `submission.yaml` 还没有放进这个仓库。

## 架构图

![Astra PLE 当前工作架构](architecture.png)

图中的数字是一条任务的顺序。颜色只区分通道：蓝色是评测协议，棕色是 `astra-ple` 的标准输入和标准输出，绿色是模型调用，橙色是 Bash 的执行回路。

Bash 不从 `astra-ple` 直接进入容器。`PleHost` 把命令发给本机 Relay，Relay 交给 taskbridge，taskbridge 再通过原来的 WebSocket 把 `exec` 帧发回评测器，由评测器在 Task 容器里执行。

## 谁一直活着，谁随任务创建

| 模块 | 寿命 | 职责 |
| --- | --- | --- |
| 评测器 `eval/run.py` | 一次本地评测 | 连接 WebSocket，发送任务，执行容器命令，评分 |
| 官方 taskbridge | `serve.py` 进程的整个寿命 | 监听 `0.0.0.0:$PORT`，持有协议终态 |
| `scripts/ple/serve.py` | 同上 | 把一个评测会话适配成一次 `astra-ple` 运行 |
| 本机 Relay | 一个任务 | 给子进程一个只通向本机的 HTTP 入口 |
| `astra-ple` | 一个任务 | 跑共享循环，请求模型，发起 Bash |
| 模型 API | 被调用时 | 返回助手文本或 `bash` 工具调用 |
| Task 容器 | 评测器持有 | 保存工作区和交付物 |

`serve.py` 启动后一直听端口。评测器每连入一个 WebSocket，taskbridge 就调用一次 `solve(session)`。这一次调用会新建 Relay，再拉起一个 `astra-ple` 进程。任务结束时，子进程和 Relay 都退出，监听端口继续留给下一题。

## 一条任务怎么走

1. 评测器连上 WebSocket，发送 `task`。里面有题目、`workdir`、会话号和 `limits.agent_timeout_sec`。
2. taskbridge 建立 `Session`，调用 `solve(session)`。
3. `serve.py` 写出任务 JSON：`instruction`、`workdir`、`session`、`budget_sec`。`budget_sec` 来自 `session.time_left()`。
4. `serve.py` 打开 Relay，把 `TASK_RELAY_URL` 放进子进程环境，用标准输入把 JSON 交给 `astra-ple`。
5. `astra-ple` 先做任务绑定。绑定结果必须包含 `bash`，否则进程在进入循环前退出。
6. 共享循环把当前消息发给模型。模型若返回 `bash`，`PleHost` 向 Relay 发送 `POST /exec`。
7. Relay 调用 `session.exec`。taskbridge 把 `exec` 帧写回步骤 1 的那条 WebSocket。
8. 评测器在 Task 容器里执行命令，再把 `result` 帧送回来。结果经 Relay 回到 `PleHost`，共享循环把它写进下一轮消息。
9. 模型给出最终文本后，`astra-ple` 向标准输出写 `usage` 和 `final`。`serve.py` 把用量上报给评测器，把 `final` 记成 `final_message` 并作为 `solve` 的返回值。
10. taskbridge 向评测器发送 `done`。评测器只把这一帧当作终态，然后收取容器里的交付物并评分。

取消也走这条链。评测器发送 `cancel` 后，taskbridge 向 `astra-ple` 所在进程组发 `SIGTERM`。`astra-ple` 取消正在进行的模型请求。若中继返回已取消，它同样停止后续工具调用。`serve.py` 在没有最终文本时返回一句限时停止说明，taskbridge 仍用 `done` 把这句话交给评测器。

## 各模块如何工作

### 评测器

本地调试使用官方仓库的 `eval/run.py --url`。它作为 WebSocket 客户端连接已经启动的 `serve.py`，不负责编译 Astra。它拥有 Task 容器：工作目录、命令执行和交付物都在容器里。公开任务常见的作答时限是六小时，这个时限从任务消息开始计算，不是 `astra-ple` 的编译时间。

### taskbridge

实现在官方仓库的 `sample_submissions/taskbridge.py`。`serve.py` 末尾调用 `taskbridge.run(solve)`，因此协议服务跑在这个 Python 进程里，默认监听 `0.0.0.0:$PORT`，未设置时是 `8765`。

它做四件事：

- 读取评测器的 `task`、`result` 和 `cancel`。
- 把每个连接交给 `solve(session)`。
- 在 `solve` 返回、失败或被取消后，由它自己发送 `done` 或 `error`。
- 到任务时限时结束子进程，并给评测器留下很短的收尾窗口。

`Session.exec` 在 Task 容器的 `workdir` 里运行 `bash -c`。Astra 这一侧不自己创建容器。

### serve.py

`solve(session)` 是适配层，本身不请求模型，也不执行 Bash。

它从会话里取出题目、工作目录、会话号和剩余时间，编码成一份 JSON。然后调用 `taskbridge.run_process` 启动 `ASTRA_PLE_BIN` 指向的 `astra-ple`。子进程的工作目录是一个临时目录，`HOME` 也指向那里。传给子进程的环境只保留模型变量和代理变量，再由 `Relay.env` 写入 `TASK_RELAY_URL`，并让 `127.0.0.1` 不走外部代理。

标准输出按行解析。`{"type":"usage",...}` 转成 `session.usage`。`{"type":"final","text":...}` 写入 `session.final_message`。其他无法解析的行会被忽略。标准错误由 taskbridge 记入任务日志。

这里把 `stop_before_sec` 设为 `0`，所以不会额外预留一截时间；时限仍由 taskbridge 按评测器给出的剩余时间执行。

### astra-ple 和 PleHost

`astra-ple` 是 `astra-runtime` 里的一个可执行文件，入口在 `crates/runtime/src/bin/astra-ple.rs`。它从标准输入读入最多 16 MiB 的任务 JSON，然后调用 `run_agentic_loop_with_host`。

`PleHost` 实现共享循环的宿主接口，接管原来由 Astra Server 完成的两件传输：

- `execute_turn` 向 `MODEL_BASE_URL` 下的 `chat/completions` 发非流式请求，`temperature` 为 `0`。需要工具时，请求里只放一个 `bash` 函数，参数是 `command`。
- `handle_admitted_tool_calls` 只接受名为 `bash` 的调用，把 `command` 发给 `{TASK_RELAY_URL}/exec`。Relay 的地址必须是 `http://127.0.0.1`。

返回给共享循环的是已经执行完的工具结果。循环不再通过 Astra Server 或数据库去调度这个命令。

任务绑定把 PLE 容器标成临时工作区，执行器标成评测器管理的网关中继，策略只允许 `bash`，并且不开网络、凭据和人工审批。这是能力检查，不是另起一套循环。

### 共享循环

`run_agentic_loop_with_host` 仍负责回合推进、工具准入、停顿检测和回合预算。公开任务没有在这里设置硬性回合上限；运行时使用可续期的回合切片。输出长度由所配置的模型和网关决定。

循环的消息从两条固定内容开始：一条系统提示，要求在隔离文件系统里完成工程任务并核对交付物；一条用户消息，内容就是评测器给出的题目。之后每一轮模型和工具结果都追加在这个进程的消息数组里。

### 内存状态

`AgenticLoopState` 保存这次任务的对话、用量和最终文本。`StepRecorder` 用普通构造函数创建，事件只留在内存向量里，不写会话日志，也不写 MatrixOne。

状态对象仍带一个 `ThinClient`，因为共享结构要求这个字段。PLE 把它指向 `http://127.0.0.1:1`。这个端口没有 Astra 服务。模型和 Bash 都不经过它。

进程退出后，Astra 侧不保留会话、Run 或检查点。要保留的结果在评测器的运行目录和 Task 容器里。

### 模型 API

模型地址、名称和密钥来自 `MODEL_BASE_URL`、`MODEL_NAME` 和 `MODEL_API_KEY`。`MODEL_BASE_URL` 包含供应商的 API 前缀，通常是 `/v1`。本地服务如果接受任意密钥，可以用占位值。

每一轮拿到的用量会先从 `astra-ple` 的标准输出报出去，再由 `serve.py` 转成协议里的 `usage` 帧。

### Relay 和 Task 容器

Relay 是 taskbridge 提供的本机 HTTP 服务。它绑定 `127.0.0.1` 的临时端口，URL 路径里有一次性 token。`astra-ple` 当前只用 `POST /exec`。Relay 也提供读文件、写文件和 MCP 代理，这条适配没有调用它们。

Task 容器里的文件才是任务现场。`astra-ple` 的临时目录只给子进程当 `HOME` 和工作目录，不存放交付物。

### 本地 trace

设置 `ASTRA_PLE_TRACE_DIR` 后，`serve.py` 会在该目录外为每个任务创建一个权限为 `0600` 的 JSONL，并把路径放进 `ASTRA_PLE_TRACE_FILE`。文件记录任务开始、模型请求和响应、阶段回执、工具调用、工具结果和任务结束，并带序号和经过的毫秒。它去掉传输头，并脱敏 API key、模型地址和中继凭据。竞赛测试集不要设置这个目录。

## 冒烟测试替换了两端

`scripts/ple/smoke.py` 不改变中间的接法。它自己扮演评测器，向 `serve.py` 发送 `task`，并回答 `exec`。模型 API 换成同机的脚本 HTTP 服务。脚本会走一轮工具调用、取消、时限，以及连续 42 轮工具调用。`serve.py`、taskbridge、Relay、`astra-ple` 和共享循环仍是正式代码。这条冒烟不启动任何容器。

## 本地试跑的容器

README 里的 `eval/run.py --url` 和上面的冒烟不是同一种启动方式。`--url` 作答时，Docker 只拉起 Task 容器。文档里的评测器、taskbridge、`serve.py`、Relay 和 `astra-ple` 都是开发机上的进程。

![本地试跑的容器边界](containers.png)

| 组件 | 落在哪里 |
| --- | --- |
| 评测器 `eval/run.py` | 开发机进程。Harbor 作为 WebSocket 客户端去连已经启动的 `serve.py` |
| taskbridge、`serve.py`、Relay | 同一个 Python 进程，监听 `0.0.0.0:8765`。Relay 只绑定 `127.0.0.1` |
| `astra-ple`、PleHost、共享循环、内存状态 | 该进程拉起的子进程，每个任务一个 |
| 模型 API | 远程服务，或你另外启动的本地进程。PLE 不把它放进容器 |
| Task 容器 | 每个 trial 一个。Bash、`workdir` 和交付物在这里，没有出网 |
| verifier 容器 | 作答结束、交付物拷出之后才启动，每题一个。它只收交付物，不再连接 `astra-ple` |

`--url` 不会启动 serve 容器、egress 代理和 install 构建容器。`ServeAgent` 看到已有的 WebSocket 地址后，直接连过去，不再调用 `stack.start`。

12 个 rubric 任务还会带 world 应用容器，通过任务内的 MCP 提供邮箱、文档、表格或 CAD。`checks` 任务没有这些容器。README 里的 `wind-diaphragm-shear` 按 `checks` 任务来跑，作答阶段就是上面这一个 Task 容器。

### 这些边界怎么通信

作答阶段只有一条跨进 Docker 的路，就是评测器对 Task 容器的 `docker compose exec`。其余通道都在开发机上。

1. 评测器连接 `ws://127.0.0.1:8765`。`task`、`exec`、`result`、`cancel`、`usage` 和 `done` 都走这条 WebSocket，不进 Docker 网络。
2. `serve.py` 用标准输入把任务 JSON 交给 `astra-ple`，并从标准输出读 `usage` 和 `final`。这是同一台机器上的父子进程。
3. `astra-ple` 把 Bash 发到 `http://127.0.0.1:<临时端口>/<token>/exec`。Relay 和 taskbridge 在同一个进程里，调用 `session.exec` 后，仍用第 1 条 WebSocket 把 `exec` 帧送回评测器。
4. 评测器的 `HarborExecutor` 在 Task 容器里执行命令，再把退出码和输出写成 `result` 帧。容器不能主动连回 `astra-ple`。
5. `astra-ple` 按 `MODEL_BASE_URL` 直接请求模型。本地 `--url` 没有 egress，所以这个请求不经过代理容器。

评分时，Harbor 把声明过的交付物和最终说明送进一个新的 verifier 容器。`checks` 评分没有出网。`rubric` 和 `checks-judge` 的 verifier 只能访问裁判模型。

## 正式评测是不是同一套

模块关系和调用顺序是同一套：taskbridge 持有 WebSocket 终态，`serve.py` 适配一个任务，`astra-ple` 跑共享循环，Bash 仍经 Relay 回到评测器，再由评测器在 Task 容器里执行。

进程放在哪不一样。正式评测使用提交目录，而不是 `--url`。`eval/run.py <entry>` 会先构建镜像，再为每个任务启动 serve 容器。

| | 本地 `--url` | 正式评测，或 `eval/run.py <entry>` |
| --- | --- | --- |
| 评测器 | 开发机进程 | 仍在容器外 |
| taskbridge、`serve.py`、Relay、`astra-ple` | 开发机进程 | 都在 serve 容器里 |
| 模型流量 | 直接访问 `MODEL_BASE_URL` | 只能走该任务的 egress 容器 |
| Task 容器 | 每个 trial 一个 | 每个任务一个，执行方式相同 |
| serve 容器、egress | 不启动 | 每个任务一对 |
| install 构建容器 | 不启动 | 构建时运行一次，上限 30 分钟，任务开始前结束 |
| verifier | 作答后启动 | 同样在作答后启动 |

正式路径里，评测器连的是 egress 发布在 `127.0.0.1` 上的端口，由 egress 转到 serve 容器的 `8765`。serve 容器里的标准输入、标准输出和 `127.0.0.1` Relay 不出这个容器。模型请求带上容器内的代理环境变量，由 egress 转到允许的模型主机。

所以正式评测沿用同一条协议和同一套模块，但 Astra 进程从开发机挪进 serve 容器，并多出一个 egress。编译仍应放在 `install`，二进制放进 `/opt/harness`；每个任务的 `serve` 只负责在 120 秒内开始听 WebSocket。
