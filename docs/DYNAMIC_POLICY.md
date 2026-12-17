# 动态切分调度

默认 SPLIT_STRATEGY_MODES={}，现有固定文件与旧 HTTP 路由不变。新模式逐模型开启。先同步更新两端 ModelSplit，确认调度机本地策略服务的 /health 和 /models。未更新云端前不要启用最后一层端侧 FFN。

```dotenv
ALGORITHM_USE_MOCK=false
ALGORITHM_REAL_API_URL=http://127.0.0.1:8050/infer
SPLIT_STRATEGY_MODES='{"Llama-3.2-3B-Instruct":"dynamic","Qwen2.5-7B-Instruct":"dynamic_with_fallback"}'
POLICY_PROMPT_LEN=96
```

| 模式 | 行为 |
|---|---|
| fixed | 读取 FIXED_GENERATION_STRATEGY_FILES 的绝对路径，编码器使用内置协议。缺失或无效时失败 |
| dynamic | 优先请求策略服务，忽略本地固定文件。联调首选，失败可见 |
| dynamic_with_fallback | 连接、带宽探测或响应校验失败时改用本地固定方案并记录原因。HTTP 409 表示资源不足，直接拒绝加载 |

只有两款 Llama 3.2 Instruct、Qwen2.5-7B-Instruct、Erlangshen-MegatronBert-3.9B-Chinese 支持新增动态模式。DeepSeek-Coder-33B 继续固定 7/49。Erlangshen 还需 ERLANGSHEN_ENCODER_ENABLED=true，变更头数或执行端侧 FFN 前须在两端配置匹配的动态 v3 工件及分类器。v2 只适用原固定布局。模型加载失败不会触发第二次自动加载。

触发请求可选传正整数 prompt_len，按 token 计。队列任务通过新增可空列 schedule_tasks.prompt_len 保存，启动时自动补列。未传时使用 POLICY_PROMPT_LEN，默认 96。决策发生在加载阶段，多轮对话不会逐 token 重选。设备标签是进程逻辑编号，物理显卡由已有准入配置选择。

调度器发送 task_id、模型、长度、两端模型规格、资源和网络指标。策略服务补齐模型存储需求与状态版本。动态响应必须回传相同的 task_id、模型和完整逐层分区。调度器检查层号、头数、完整 GQA、二值 FFN、头数统计和可选的分区摘要；不检查发布验收标记。候选摘要按仅含 layer_id、head_assignments、ffn_assignment 的排序键紧凑 JSON 计算 SHA-256。它不同于引擎包含模型和协议版本的完整性摘要。

由 GET /api/v1/schedule/tasks/{task_id}/strategy 查看 strategy_source、candidate_id、candidate_catalog_version、partition_sha256、policy_latency_ms 和 fallback_reason。原有 Open WebUI 分层展示接口保持兼容。

回退时先停止接收新任务，等待执行结束并卸载，恢复原固定文件和 SPLIT_STRATEGY_MODES={}，再重启调度服务。已加载任务不会因配置变化自动重新切分。

验证命令为 python -m unittest discover -s tests。跨仓库的 46 项检查位于 split-strategy/scripts/check_scheduler_contract.py。
