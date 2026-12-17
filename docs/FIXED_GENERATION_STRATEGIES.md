# 临时使用固定生成切分配置

`DeepSeek-R1-Distill-Llama-8B` 和 `Meta-Llama-3.1-8B-Instruct` 都在调度模型目录中，
用户可选择并触发调度。固定/动态策略决定如何取得分区，不改变模型可选性。

默认 `FIXED_GENERATION_STRATEGY_FILES={}`。固定模型需要相应文件，其他模型沿用原路由。按模型覆盖见 [动态策略](DYNAMIC_POLICY.md)。
需要临时固定时，在 backend 节点配置以下 JSON 映射（本例为 nss-d）：

```dotenv
FIXED_GENERATION_STRATEGY_FILES='{"DeepSeek-R1-Distill-Llama-8B":"/home/nss-d/wyy/ModelSplit/configs/deepseek_r1_distill_llama_8b_layer_wise.json","Meta-Llama-3.1-8B-Instruct":"/home/nss-d/wyy/ModelSplit/configs/meta_llama_3_1_8b_instruct_layer_wise.json"}'
```

这两个既有配置均为32层、每层32 heads，Edge/Cloud每层各16 heads；FFN按层交替，
各端承担16层。使用配置文件实际内容，不在算法请求失败后才回退，也不把文件改成
固定比例生成器。替换文件可调整策略，但生产配置/源码摘要也须重新审核。

- 两个8B：目录/API的 `strategy_kind=fixed_layer_wise`，直接读本机 JSON，完全跳过
  `request_algorithm_decision()`，不会请求8050。
- BERT：仍为 `fixed_bert_encoder`，12层 attention/FFN由Cloud编码，Edge保留必要
  组件和分类头，不调用算法服务。禁止用生成模型映射覆盖BERT协议。
- 未配置的Llama3B：仍为 `algorithm`，继续请求已配置策略接口。

固定策略仍经过显存准入、排队、slot/binding分配、`/load_strategy`、完整性确认、
请求计数和会话回收。文件也执行现有严格层数/head/FFN验证；FFN=2沿用统一Cloud1
兼容并记录调整。配置错误、文件丢失/非法、模型名不匹配均失败，不隐式请求动态策略。

取消某个模型的固定配置时，从映射中移除该项；恢复全部生成模型动态策略时改回
`{}`，重新受控启动后生效。策略已保存在任务快照中，修改设置不改变已加载任务。

CPU回归覆盖模型可选API、三模型无算法请求、原策略默认行为、文件内容应用、非法
映射/文件拒绝、任务策略持久化和策略展示。这些CPU检查本身不代表GPU验收。

2026-11-11后续正式双CUDA基础功能验收已通过，范围和限制见
[FORMAL_ACCEPTANCE_20261111.md](FORMAL_ACCEPTANCE_20261111.md)。
