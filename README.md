# splitwise_cloud

[动态切分配置](docs/DYNAMIC_POLICY.md) 支持按模型启用同机 CPU 策略服务，未配置时保持原路由。

`splitwise_cloud` 是 ModelSplit 边云推理系统的 scheduler/backend。它不执行推理，而是管理用户会话、策略计算、runtime slot、模型加载、完整性确认、任务进度和云端 decode 进程。

## 核心能力

- 使用 OpenWebUI access token 初始化边端 session。
- 串行调度策略计算，维护 loading/cloud slot 等待队列。
- 采集 Prometheus 设备指标和网络指标。
- 配置固定文件的生成模型读取本地分区，保留动态 `/infer` 路由供其他部署使用。编码模型使用内置固定协议。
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
  -> 选择固定分区或动态策略，正式双机目录全部使用固定策略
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
POST /api/v1/schedule/tasks/{task_id}/release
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
| `RUNTIME_INTEGRITY_TOKEN` | backend/runtime 共享的进度、完整性和任务级释放令牌 |
| `ERLANGSHEN_ENCODER_ENABLED` | 在已安装对应工件和登记的部署启用 Erlangshen，默认关闭 |
| `DISABLED_MODEL_TYPES` | 从本部署目录排除模型并拒绝发起调度，逗号分隔 |

`GET /api/v1/schedule/models` 返回 `capability`、`capabilities`、`deployment_mode` 和 `strategy_kind`。以下为 A100/nss-d 双机正式目录。

| 模型 | 用途 | 策略 |
|---|---|---|
| `Llama-3.2-1B-Instruct` | 生成 | 本地固定 JSON |
| `Llama-3.2-3B-Instruct` | 生成 | 本地固定 JSON |
| `Qwen2.5-7B-Instruct` | 生成 | 本地固定 JSON |
| `DeepSeek-Coder-33B-base` | 基础模型代码补全，FP16 扩维混淆 | 固定 JSON，62 层，每层端云 7/49 个 Q 头 |
| `Erlangshen-MegatronBert-3.9B-Chinese` | 2816 维嵌入、中英文新闻四分类 | 内置 `fixed_bert_encoder`，48 层每层端云各 20 个注意力头 |

正式调度用 `FIXED_GENERATION_STRATEGY_FILES` 指定四个生成模型的本地分区文件。文件缺失或非法时任务失败。未配置动态覆盖时，表中五款模型都跳过 `8050`。旧适配和独立验证说明仍在文档目录中。

通过 `POST /api/v1/schedule/tasks/{task_id}/release` 可以释放当前会话已完成任务的两个模型槽位。调用携带 OpenWebUI token 和 `Session-Id`，活动请求期间返回 `409`，双端确认后释放 binding，既有登录会话保留。详见 [边端前端对接说明](docs/对接/EDGE_FRONTEND_INTEGRATION.md)。

`OPENWEBUI_SKIP_SIGNATURE_VERIFY=true` 只适合受控联调环境。能够取得 OpenWebUI JWT secret 时应设为 `false`。

## 当前正式部署

A100 为 CUDA Cloud，运行调度（18010）和托管 Decode（19020 / 15200）。nss-d 为 CUDA Edge，运行 Prefill（19001 / 15151）、Coordinator（19000）、OpenAI API（19003）和 WebUI（19010）。云端槽位上限为 1。

Qwen 的混淆权重工件仍为 FP16。CUDA 在初始扰动后使用 FP32 激活、投影计算、注意力和 KV 缓存。线性层按需临时转换权重。该模式增加显存与计算开销，云侧准入要求至少 24576 MiB 空闲显存。

使用部署版本配套的 `ops.py check` 核对资源和配置。调度启动后检查 `http://127.0.0.1:18010/`。Decode 的 `/health` 和 `/runtime_state` 分别显示进程和模型状态。

## 监控与调度指标

正式 A100 云端与 nss-d 边端使用 [双机 Grafana 部署说明](monitor/deployment/README.md)。调度依赖 Prometheus 的实测样本完成资源预检查和策略请求。云端 Prometheus 监听回环 19091，调度页通过 3001 嵌入原有仪表板。启动后检查两端共四个采集目标及各设备面板。

### 历史三机 Docker 环境

以下命令供原昇腾云端和两个 CUDA 边端使用。不要在正式双机环境并行启动该配置。

```bash
docker-compose --env-file monitor/.env -f monitor/docker-compose.yml up -d prometheus grafana
curl -fsS http://127.0.0.1:9091/-/ready
curl -fsS 'http://127.0.0.1:9091/api/v1/targets?state=active'
curl -fsS http://127.0.0.1:3001/api/health
```

三机配置中 Grafana 默认使用 3001。若 Prometheus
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

## DeepSeek-Coder-33B-base 双机正式部署

对应发布 `coder33-20261224`。聊天选择器按运行时和调度目录的交集显示四款生成模型，Erlangshen 仍在文本工作台。Coder 为代码补全基础模型，不启用 FastKV。云端只放公开扩维权重，端侧 Prefill 持有私有置换和 OSNIP，Coordinator 可使用本机置换还原输出。OpenAI 角色和 Decode 不得登记端侧私有文件。

在已有双机部署根目录使用 `python3 -B scripts/prepare_coder33.py "$FINGERPRINT" "$OUTPUT"`（脚本位置按实际路径指定）。指纹来自已核验的配对工件，输出为本机新建的私有暂存目录。脚本读取本机 `releases/ds33-fp16/verified.json` 与候选角色登记，仅向原正式配置追加 33B，校验 FP16、7392 维、分区和角色边界。保留正式端口、原四款登记、GPU 绑定和并发设置。云端托管进程启动等待至少 480 秒，Prefill 及云端确认等待至少 600 秒。其他部署仍须显式启用，不自动扫描模型目录。

发布前备份两端配置、版本清单及调度数据库，确认服务已停且无任务。将生成的配置随新发布清单一起应用，勿直接覆盖运行中服务。两端从部署根目录执行 `python3 releases/coder33-20261224/release.py verify`。同目录 `ops.py` 沿用 GPU 占用保护，先端后云启动。核对目录和双端任务、工件指纹、实际补全及释放。回退前释放并先云后端停止，再在两端执行该版本 `release.py rollback`。本机私有配置、模型工件、数据库及备份不纳入 Git。

在 `FIXED_GENERATION_STRATEGY_FILES` 现有 JSON 映射中增加键
`DeepSeek-Coder-33B-base`，值为调度机上
`ModelSplit/configs/deepseek_coder_33b_osnip_fixed.json` 的绝对路径。
缺少此映射时，该模型默认不出现在目录中。运行时登记名为
`deepseek-coder-33b-base`。固定策略要求每层端侧 7 个 Q 头、云侧 49 个 Q 头，
FFN 全在云侧。端、云空闲显存准入下限分别为 8192 MiB 和 73728 MiB。

端云使用不同物理卡号时，可设置 `ADMISSION_GPU_ID=0` 和
`ADMISSION_CLOUD_GPU_ID=1`，分别检查端侧 0 号卡与云侧 1 号卡。
云侧配置留空时沿用前者。该配置只选择准入指标，实际进程的 CUDA 设备绑定
及监控采集目标需与对应物理卡一致。

## Dual CUDA closeout-v1

On the single-slot A100/nss-d deployment use ADMISSION_GPU_ID=0 to require a fresh matched used/free sample for GPU 0 on both machines, first at admission and again before dispatch. Missing or ambiguous data blocks loading. The two hosts must share a clock reference. TASK_SCOPED_UNLOAD=true requires both runtimes to support task-specific release. Keep the same deployment-local integrity setting on both roles. MODEL_IDLE_SECONDS=1200 and MODEL_IDLE_WAITING_SECONDS=300 release idle completed tasks after 20 minutes or 5 minutes with another session waiting. A zero MODEL_IDLE_SECONDS disables this maintenance step. Session heartbeat is independent. Enable only after the runtimes have been upgraded. RUNTIME_RELEASE_GRACE_SECONDS=0 disables warm model retention after logout.
