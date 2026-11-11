# 正式调度基础功能验收（2026-11-11）

本记录对应 nss-d RTX5090 Cloud / nss-m RTX4090 Edge 的实际HTTP/gRPC部署。
验收后用户要求服务停机释放显卡；代码发布不等于恢复运行或授权占用设备。

已完成五模型基础调度/加载及请求验收：两款Llama3B、普通DeepSeek Llama8B、
普通Meta Llama3.1 8B与既有混淆BERT。生成模型完成非流式、SSE、取消及切换检查；
BERT完成向量与AG News分类。3B-Instruct使用prompt-only Aloepri+OSNIP，Base沿用
原Aloepri，BERT与两个8B不迁移OSNIP。

本次节点配置使两个8B使用固定生成配置，BERT仍固定编码协议，两款3B动态访问
既有策略服务。代码默认 `FIXED_GENERATION_STRATEGY_FILES={}` 未改变；固定策略
通过节点配置选择，不绕过准入、完整性或slot/binding检查。动态Llama请求和响应
接受对应的官方HF标识，同时严格区分Base/Instruct，避免错误策略混用。

DeepSeek和Meta两个8B的Cloud启动准入均为20480MiB，Edge仍为16384MiB。CPU边界
检查覆盖20479拒绝及20480通过；调度完整CPU回归121项通过。20GiB下的长上下文容量
未额外验收，不能把门槛调整写成容量保证。旧权重释放前的空闲显存预检和采样延迟，
仍可能阻止两个8B直接互切；失败任务应正常释放新binding并保留旧模型。

上述为基础功能验收，不包含长上下文、并发/性能、攻击/隐私或普遍回答质量评估。
真实数据库、节点env、模型路径、注册表和密钥不随源码发布。保持各机器自己的环境，
使用已部署的启动器和监控就绪检查，不用开发启动命令另开托管Decode实例。
