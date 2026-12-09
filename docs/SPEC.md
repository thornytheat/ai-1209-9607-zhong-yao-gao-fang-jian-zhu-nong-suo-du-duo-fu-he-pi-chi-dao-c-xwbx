# 数据契约与接口规范

## 1. 煎煮釜化验记录 (`KettleAssayRecord`)

| 字段 | 类型 | 说明 | 约束 |
|---|---|---|---|
| `run_id` | `str` | 单次釜次化验记录唯一键 | 非空，用于规范排序与迟到撤回 |
| `kettle_id` | `str` | 煎煮釜编号（如 `K-01`） | 空字符串视为填充槽位 |
| `shard_id` | `str` | 车间产线分片标识 | 如 `line-A`、`line-B` |
| `assay_ts` | `float` | 化验/采样时间戳 | 当指定 `cutoff_ts` 时，大于阈值的记录被围栏拦截 |
| `brix_pct` | `float \| None` | 折光糖度（%） | 物理范围 `[0.0, 95.0]`；`-999.0`/`None`/`NaN`/`inf` 视作缺失哨兵 |
| `relative_density` | `float \| None` | 药液相对密度 | 物理范围 `[0.80, 1.80]` |
| `steam_flow_kg_h` | `float \| None` | 蒸汽流量（kg/h） | 非负有限值，允许含大基线偏移 |
| `vacuum_kpa` | `float \| None` | 真空浓缩压力（kPa） | 物理范围 `[0.0, 150.0]` |
| `target_paste_brix` | `float \| None` | 终膏折光糖度化验标签（%） | 物理范围 `[0.0, 98.0]` |
| `is_wash_slot` | `bool` | CIP 清洗空釜标记 | `true` 时样本权重与数值贡献严格归零 |
| `sample_weight` | `float` | 样本权重 | 默认 `1.0`；`<= 0` 或非有限值视作无效槽位 |

## 2. 浓缩规程版本快照 (`RecipeSnapshot`)

- `recipe_version`: 规程版本号（如 `v1`、`v2`）
- `brix_scales`: 4 维特征缩放系数 `(brix, density, steam, vacuum)`
- `weights`: 4 维线性预测参数
- `bias`: 截距偏置
- `step_index`: 累计有效步数
- `lock_rev`: 乐观锁修订号（每次提交、撤回或回滚递增）
- `state_epoch`: 状态纪元号（撤回重算或版本回滚时递增，用于隔离跨版本残留累积态）

## 3. 数值与一致性不变量

1. **批切分与分片等价性**：在同一批有效样本与初始参数下，逐条单步累积、任意微批切分、全批单次计算、乱序重排及多产线分片合并产生的更新后权重与偏置应保持一致。
2. **无效槽位零贡献**：任意数量的 `is_wash_slot=true` 空釜、空编号填充槽及含缺失哨兵的样本，对特征均值、方差、梯度及权重更新不产生任何偏移。
3. **未来时间窗隔离**：大于 `cutoff_ts` 的化验记录不进入规范化统计与权重步进。
4. **撤回与回滚隔离**：撤回指定 `run_id` 后基于剩余有效样本从基线重建参数；版本回滚后拒绝携带旧版本号或旧 `state_epoch` 的累积态提交。

## 4. HTTP API 路由

| 方法与路径 | 说明 |
|---|---|
| `GET /healthz` | 服务存活与数据库连通状态 |
| `GET /routes` | 已注册 HTTP 路由列表 |
| `GET /api/v1/recipes/active` | 查询当前生效浓缩规程快照与活跃釜次计数 |
| `POST /api/v1/batches/ingest-commit` | 接入釜次样本、对齐累积并幂等提交（需携带 `idempotency_key` 与 `expected_lock_rev`） |
| `POST /api/v1/batches/retract` | 撤回迟到/作废的 `run_ids` 并触发干净重算 |
| `POST /api/v1/recipes/rollback` | 回滚至目标 `target_version` 并隔离旧版本累积状态 |
| `GET /api/v1/recipes/trials` | 列出试算记录（可选 `status` 过滤） |
| `POST /api/v1/recipes/trials` | 只读试算候选规程，不改动线上规程/权重/生效釜次 |
| `POST /api/v1/recipes/trials/promote` | 持试算围栏令牌晋级候选规程，原子互斥且重试幂等 |
| `GET /api/v1/diagnostics/parity` | 执行轻量多切分等价性校验并返回误差摘要 |

## 5. 试算与晋级契约

### 5.1 只读试算（`POST /api/v1/recipes/trials`）

- 试算在**瞬时候选规程快照**上复用与线上提交完全相同的确定性校准管线
  （接入→掩码→矩→缩放→折叠→步进→裁决），不写入 `recipe_versions`、
  不推进 `lock_rev`/`state_epoch`、不登记生效釜次。
- 试算结果绑定试算发起时刻的 `baseline_lock_rev` 与 `baseline_state_epoch` 围栏令牌，
  并生成内容摘要 `digest`（候选版本 + 规范排序 `run_ids` + 模拟参数）。
- **切版一致性**：候选规程晋级后，对同一批记录在线重算得到的权重、偏置与步数，
  必须与试算模拟值逐值相等（共享同一管线函数，浮点结果位级一致）。

### 5.2 晋级失效与互斥（`POST /api/v1/recipes/trials/promote`）

- 试算之后若发生收釜（在线提交）、迟到记录撤回或规程回切，`lock_rev`/`state_epoch`
  已推进；携带旧令牌的晋级返回 `409 conflict` 且台账保持不变。
- 裁决未通过的试算（`verdict.approved=false`）即使令牌新鲜也返回
  `422 promotion_blocked`，台账保持不变。
- 晋级与回切在同一 `BEGIN IMMEDIATE` 事务内完成检查与切换，写事务由进程内锁串行化，
  并发双方只有一个生效，落败方在乐观锁修订号校验处干净失败。
- 成功晋级后试算置 `promoted` 并登记幂等键；同一试算的重试返回去重回执，不重复生效。

### 5.3 突涌釜系统裁决（`decoct_drift_fence.adjudicate_promotion`）

- 蒸汽突涌离群釜以**受信基线参数**计算的釜级残差 MAD z 分识别，避免提案通过过拟合
  突涌釜而抹除自身离群信号。
- 非突涌的可靠釜集合必须在容差 `surge_core_tolerance` 之外取得真实残差改进；
  若表观收益仅来自突涌釜而可靠核心退化或原地踏步，裁决
  `surge_driven_line_drift` 拦截；存在可靠核心真实改进时连同突涌釜一并放行。
- 全部釜均被判为突涌离群时以 `all_kettles_surge_outliers` 拦截；
  无离群釜时退回常规版本/纪元/漂移/活跃率门禁。

### 5.4 资源预算

- 800 釜规模下，试算路径相对现网管线的耗时比与峰值内存比均不得超过 3×
  （`cli trial-bench --items 800`，探针 `run_trial_overhead_bench`）。
