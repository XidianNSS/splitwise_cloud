# splitwise_cloud

`splitwise_cloud` 是 ModelSplit 边云推理系统的 scheduler/backend。它不执行推理，而是管理用户会话、策略计算、runtime slot、模型加载、完整性确认、任务进度和云端 decode 进程。

## 核心能力

- 使用 OpenWebUI access token 初始化边端 session。
- 串行调度策略计算，维护 loading/cloud slot 等待队列。
- 采集 Prometheus 设备指标和网络指标。
- 生成模型同步调用算法服务 `/infer` 获取 layer-wise 策略；BERT 使用固定编码协议并跳过算法服务。
- 向 edge prefill 和 cloud decode 下发 `/load_strategy`。
- 聚合 strategy/integrity/runtime-load 三段进度。
- 管理 edge/cloud slot、binding、session lease 和资源回收。
- 调度任务失败时，在同一事务释放该任务未持有 slot 的 pending binding；旧模型或已拥有 slot 的绑定继续由 runtime 对账管理。
- 启动、停止并对账 backend 托管的 cloud decode 子进程。
- 启动时恢复任务队列和 runtime ownership，运行期间周期 reconcile。
- 提供管理员运行态 dashboard 和只读告警信息。

正式运行和开发联调使用同一套业务协议；mock runtime、mock algorithm 和 mock frontend 仅是开发工具。

## 系统流程

```text
OpenWebUI/边端前端
  -> POST /api/v1/session/init
  -> POST /api/v1/schedule/trigger
  -> 采集 edge/cloud/network 指标
  -> 生成模型: algorithm POST /infer
     BERT: backend 生成固定 12 层编码协议
  -> 分配 edge/cloud runtime slot
  -> ModelSplit POST /load_strategy
  -> runtime progress/integrity callback
  -> task completed
  -> 前端从边端 OpenAI API 发起 chat completion 或 embedding
```

任务状态通过轮询或 SSE 返回。边端和云端各自进度为：

```text
strategy 40% + integrity 30% + runtime load 30%
```

## 目录结构

```text
backend/
├── app/
│   ├── api/v1/        # auth、session、schedule、admin runtime
│   ├── core/          # 配置、env、lifespan、安全
│   ├── db/            # SQLite engine/session
│   ├── models/        # ORM 数据模型
│   ├── schemas/       # API schema
│   ├── services/      # 调度、slot、恢复、指标和进程管理
│   └── web/           # dashboard 路由
├── .env.example
├── .env.prod
└── requirements.txt
frontend/              # dashboard 静态资源
docs/对接/             # 当前三方对接协议
docs/archive/          # 历史设计/迁移文档
monitor/               # Prometheus/Grafana 配置
scripts/               # backend 启动脚本
tests/                 # unittest 与开发 mock
```

## 关键模块

| 模块 | 职责 |
|---|---|
| `schedule_orchestrator.py` | 调度主流程、策略与 runtime 下发 |
| `schedule_queue.py` | strategy/loading 排队 |
| `algorithm_dispatcher.py` | 算法请求和响应规范化 |
| `runtime_dispatcher.py` | runtime 控制面调用 |
| `decode_server_process_manager.py` | cloud decode 子进程和端口 |
| `runtime_state_transition_service.py` | slot/binding 的原子状态转换和所有权前置校验 |
| `runtime_slot_reconcile_service.py` | 数据库与真实 runtime 对账 |
| `runtime_control_service.py` | state、unload、完整性转发 |
| `schedule_recovery.py` | backend 启动任务恢复 |
| `slot_reaper.py` | session/slot 回收 |
| `prometheus_metrics.py` | NVIDIA/Ascend 指标采集 |
| `network_probe.py` | RTT、丢包和可选 iperf3 |

## API 概览

### OpenWebUI 用户接口

```text
POST /api/v1/session/init
POST /api/v1/session/heartbeat
POST /api/v1/session/close
POST /api/v1/schedule/trigger
GET  /api/v1/schedule/models
GET  /api/v1/schedule/tasks/{task_id}
GET  /api/v1/schedule/tasks/{task_id}/stream
GET  /api/v1/schedule/tasks/{task_id}/strategy
GET  /api/v1/schedule/runtime/slots
GET  /api/v1/schedule/runtime/bindings
GET  /api/v1/schedule/queue/loading
```

除 SSE 使用 query token 外，其余接口使用 `Authorization: Bearer <OpenWebUI token>`；调度触发还需要 `Session-Id`。

### Runtime 接口

```text
POST /api/v1/schedule/runtime_callback/edge
POST /api/v1/schedule/runtime_callback/cloud
POST /api/v1/schedule/runtime/confirmation/cloud
```

三类 runtime 回调都必须携带共享的
`Authorization: Bearer <RUNTIME_INTEGRITY_TOKEN>`。backend 还会校验 task、session、binding
和 slot 所有权；旧 allocation 的迟到回调返回成功但被幂等忽略，不会修改当前任务。

### 管理接口

```text
POST /api/v1/login
GET  /api/v1/admin/runtime/overview
GET  /
```

管理员 overview 使用 backend 自己签发的 admin JWT。根路径是运行态 dashboard。

详细协议见 [docs/对接](docs/对接)。

## 环境安装

```bash
python -m venv venv
source venv/bin/activate
pip install -r backend/requirements.txt
```

正式机器也可以使用 conda；`scripts/run_server.sh` 优先激活
`BACKEND_CONDA_ENV`，默认环境名为 `splitwise_backend`，找不到 conda 时回退到项目 `venv`。

## 环境配置

当前仓库保留：

- `backend/.env.example`：脱敏模板。
- `backend/.env.prod`：当前正式部署参考。

复制模板创建自己的配置：

```bash
cp backend/.env.example backend/.env.local
```

使用 `BACKEND_ENV_FILE` 显式选择；未设置时读取 `backend/.env`：

```bash
BACKEND_ENV_FILE=backend/.env.local bash scripts/run_server.sh
```

关键配置：

| 配置 | 用途 |
|---|---|
| `SERVER_PUBLIC_BASE_URL`, `BACKEND_BASE_URL` | 前端地址和 runtime callback 基地址 |
| `SQLITE_DB_PATH` | SQLite 文件 |
| `OPENWEBUI_*` | OpenWebUI JWT 校验 |
| `ALGORITHM_*` | 正式算法地址、开发测试地址和超时 |
| `FIXED_GENERATION_STRATEGY_FILES` | 可选 JSON 映射：为指定生成模型读取本机固定分区文件，跳过策略 HTTP |
| `PROMETHEUS_URL`, `ASCEND_IPS` | 指标源和设备类型 |
| `MODELSPLIT_DEV_ROOT`, `MODELSPLIT_PYTHON_BIN` | cloud decode 代码和 Python |
| `CLOUD_SLOT_*` | slot 数量、HTTP/gRPC 端口、设备和回收时间 |
| `RUNTIME_INTEGRITY_TOKEN` | backend/runtime 共享的进度与完整性回调 token |

`GET /api/v1/schedule/models` 返回每个模型的兼容字段 `capability`、能力数组
`capabilities`、`deployment_mode` 和 `strategy_kind`。`BERT-Base-Uncased` 当前提供
`embeddings` 与 `text_classification`，正式部署为 `encrypted + fixed_bert_encoder`；
它仍经过资源预检查、slot 分配、加载、完整性确认和回收，但不会调用 Llama/Qwen
切分算法。

生成模型也可临时使用固定配置：`FIXED_GENERATION_STRATEGY_FILES` 默认 `{}`，保持
原有动态策略。部署时可将两个 8B 名称映射到各自的 ModelSplit 分区 JSON 绝对路径，
模型仍可选择并完整走调度、加载和推理，目录/API 会标记 `fixed_layer_wise`。
缺失或非法配置会使任务失败，不自动回退请求算法服务；BERT 保留内置固定协议，
其他未配置的生成模型仍请求动态策略。示例与恢复方式见
[生成模型固定切分配置](docs/FIXED_GENERATION_STRATEGIES.md)。

当前 scheduler catalog 与 ModelSplit runtime 的关系如下：

| scheduler 模型 | runtime 名称 | 当前正式端到端状态 |
|---|---|---|
| `Llama-3.2-3b` | `Llama-3.2-3B` | 可用，chat completion |
| `Llama-3.2-3B-Instruct` | 同名 | 可用，chat completion |
| `BERT-Base-Uncased` | 同名 | 可用，embeddings / AG News 英文分类 |
| `DeepSeek-R1-Distill-Llama-8B` | 同名 | 开发接入；同机及 nss-d CUDA/Ascend 跨机隔离短序列验证通过，尚未部署 |
| `Meta-Llama-3.1-8B-Instruct` | 同名 | 开发接入；本机动态调度、CUDA/Ascend 固定跨机短序列通过，跨机动态调度未验收，尚未部署 |

ModelSplit 已有 DeepSeek 1.5B/14B 的代码级
adapter/config 接入，但它们还没有加入当前 scheduler catalog，不能从正式前端调度。
其中 DeepSeek 14B 当前只完成配置形状与工厂路由测试，尚未完成
真实权重加载和端到端推理验收，不能视为正式可用模型。

DeepSeek-R1-Distill-Llama-8B 使用 32 层/32 heads 规格，普通生成启动门槛为边端
16 GiB、云端 24 GiB 可用显存；门槛不代表长上下文显存保证。策略中的 split FFN
值 2 在统一策略处理入口一律投影为整层 Cloud，不按模型区分，并记录
`runtime_adjustments`；已有 0/1 和 attention head 分配保留。BERT 固定策略不调用
动态算法，其既有分配保持不变。详见
[隔离验证说明](docs/DEEPSEEK8B_VALIDATION.md)。`CLOUD_SLOT_LOG_DIR` 可为独立验证
隔离托管进程日志，默认仍为 `/tmp/modelsplit_phase2_logs`。

Meta Llama 3.1 8B 的规格、准入、本机调度及固定跨机实验见
[验证记录](docs/META_LLAMA31_8B_VALIDATION.md)。独立验证工具可用 `--output-root`
将结果写入本开发克隆 `.private` 内的模型专用目录；不会改正式服务配置。

`OPENWEBUI_SKIP_SIGNATURE_VERIFY=true` 只适合受控联调环境。能够取得 OpenWebUI JWT secret 时应设为 `false`。

## 当前正式部署

```text
backend:             10.144.144.4:8010
algorithm API:       10.144.144.6:8050
Prometheus:          10.144.144.4:9091
Grafana:             10.144.144.4:3001
cloud-slot-0 HTTP:   10.144.144.4:9020
cloud-slot-0 gRPC:   10.144.144.4:51200
cloud-slot-1 HTTP:   10.144.144.4:9021
cloud-slot-1 gRPC:   10.144.144.4:51201
```

当前 slot 上限是 2，并分配到 `CLOUD_SLOT_NPU_DEVICES=0,1`。backend 启动时 bootstrap 第一个 cloud slot；额外 slot 按需启动。停止 backend 时会清理其托管的 cloud decode 进程。

## 启动

正式配置：

```bash
BACKEND_ENV_FILE=backend/.env.prod bash scripts/run_server.sh
```

开发便捷脚本 `scripts/run_server_dev.sh` 固定读取 `backend/.env.dev`。仓库不再保存机器专用 `.env.dev`，使用前自行从 `.env.example` 复制并填写：

```bash
cp backend/.env.example backend/.env.dev
bash scripts/run_server_dev.sh
```

启动检查：

```bash
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8010/
curl -sS http://127.0.0.1:9020/health
curl -sS http://127.0.0.1:9020/runtime_state
```

backend 当前没有 `/health` 路由；根 dashboard 返回 `200` 可用于 HTTP 存活检查。

## 监控与调度指标

Prometheus 不只是展示组件：scheduler 的资源预检查和算法请求依赖其 CPU、内存及
逐卡 GPU/NPU 指标。正式调度前至少启动 Prometheus，并确保三台机器的
node-exporter、两台边端的 DCGM exporter 和云端 Ascend exporter 可被抓取：

```bash
docker-compose --env-file monitor/.env -f monitor/docker-compose.yml up -d prometheus grafana
curl -fsS http://127.0.0.1:9091/-/ready
curl -fsS 'http://127.0.0.1:9091/api/v1/targets?state=active'
curl -fsS http://127.0.0.1:3001/api/health
```

正式云端的 3000 端口由 Open WebUI 使用，因此 Grafana 使用 3001。若 Prometheus
不可达，指标查询会回退为诊断用默认值，但不能将这些值视为真实资源余量；正式模型
调度前必须确认所有 node/GPU/NPU target 均为 `up`。

## 数据与恢复

backend 使用 SQLite。启动时会：

1. 创建表并补充当前必要列。
2. 初始化默认设备和管理员。
3. 恢复非终态任务。
4. 标记过期 session。
5. 对账已有 runtime slot/ownership。
6. bootstrap cloud slot 并启动周期 reaper。

不要手工只修改某一张 slot/binding/task 表；数据库状态必须与 runtime
`/runtime_state` 一起维护。所有 slot/binding 写入统一经过状态转换服务，并以
`(owner_session_id, owner_binding_id, task_id)` 作为 allocation 身份；状态快照或
所有权不匹配时转换会拒绝，避免迟到回调覆盖后来分配的任务。

周期 reconcile 默认每 5 秒执行。每个维护步骤使用独立数据库 session，单个步骤或单个坏 slot 的异常会被记录并跳过，外层循环会继续下一轮；后台任务若意外结束，lifespan 还会记录 critical 状态。该机制负责 session 过期、slot/runtime 对账、空闲回收、托管进程检查和 waiting task 推进。

## 测试

```bash
python -m compileall backend/app tests
python -m unittest discover tests
```

重点回归：

```bash
python -m unittest tests.test_session_and_slot_lifecycle -v
python -m unittest tests.test_prometheus_metrics -v
python -m unittest tests.test_bert_scheduler -v
```

`tests/test_algorithm_api.py` 是需要算法服务已启动的手工探测脚本，不是 `unittest.TestCase`：

```bash
python tests/test_algorithm_api.py
```

开发工具：

- `tests/mock_edge_client.py`
- `tests/mock_algorithm_server.py`
- `tests/mock_edge_runtime_server.py`
- `tests/mock_cloud_runtime_server.py`
- `backend/print_algorithm_request_preview.py`

## 对接文档

- [文档索引](docs/README.md)
- [边端前端](docs/对接/EDGE_FRONTEND_INTEGRATION.md)
- [ModelSplit Runtime](docs/对接/RUNTIME_CONTROL_PORT_INTEGRATION.md)
- [算法服务](docs/对接/ALGORITHM_STRATEGY_INTEGRATION_BRIEF.md)
- [云端按可用显存动态选卡开发指导](docs/CLOUD_ACCELERATOR_DYNAMIC_PLACEMENT_DEVELOPMENT_GUIDE.md)（规划文档，功能尚未实现）

`docs/archive/` 仅保存历史方案和迁移记录，不作为当前代码依据。

### Expanded Instruct models

The dual-node deployment replaces old 3B-Instruct artifacts and adds 1B-Instruct.
Pin both names in `FIXED_GENERATION_STRATEGY_FILES` to the expanded fixed layouts
in ModelSplit. FP32 admission: 1B 10 GiB per role, 3B 20 GiB per role; these
startup thresholds are not a long-context memory guarantee. Other model mappings
remain unchanged.

Large expanded deliveries need node loading confirmation windows
`RUNTIME_INTEGRITY_CONFIRMATION_TIMEOUT_MS=180000` and
`RUNTIME_CONFIRMATION_FORWARD_TIMEOUT_SECONDS=180`. This does not change inference
timeouts. Edge reconciliation preserves active loading allocations across slow
state queries and ignores observations superseded by callbacks or reallocations.
