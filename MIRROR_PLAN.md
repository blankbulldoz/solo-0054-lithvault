# 镜像盘应急复制计划（mirrorplan）

主盘疑似故障、镜像盘剩余空间放不下全部归档时，值班员需要按恢复优先级挑选
对象，把有限的实写字节花在最有价值的对象上。本包给出可预览、可执行、
可复核的镜像计划，并明确区分"已证实最优"与"启发式方案"。

## 核心规则

1. **只承认完全可从镜像恢复的对象**。对象的每个块要么镜像盘上已有可信
   副本（零成本），要么能在主盘找到可信来源复制过去。依赖主盘疑似坏块
   （`unreadable`/`corrupt`）或两块盘都不存在的块的对象直接判不可行，
   不计入任何收益。
2. **实写按块去重计费**。两个高优先对象共用的大块只写一次；镜像盘已有的
   块零成本。计划里的 `write_bytes` 是并集实写字节，不是对象大小之和。
3. **收益只统计恢复权重**。已在镜像盘上齐备的对象（`already_mirrored`）
   零成本计入恢复总权重；入选对象（`selected`）的权重之和为新增收益。
4. **执行前重新核验**。执行阶段不信任预览快照，重新探测每个块并复核剩余
   预算与本次可写限额。盘面漂移默认按当前盘面重新规划再执行；`strict`
   模式直接拒绝并返回变化明细。预算不足时拒绝执行，不做部分写入。

## 求解策略与"不能当成已证实最优"

这是带共享固定成本的背包变种（NP 难）：

| 规模 | 方法 | 标记 |
| --- | --- | --- |
| 对象数 ≤ `exact_limit`（默认 24） | 分支限界 DFS，密度贪心播种，按块共享度摊分的分数背包上界剪枝 | `mode=exact, proven_optimal=true` |
| 超过阈值，或 DFS 触达节点上限 | 边际密度贪心（每轮选 边际权重/边际实写成本 最大者） | `mode=heuristic, proven_optimal=false` |

启发式模式同时给出**理论上界** `upper_bound` 与差距 `bound_gap`：
`bound_gap` 是同一预算下"最多还可能多保住多少权重"的放松估计（按块被
引用次数摊分价格后的分数背包），是合法上界而非已证实可达值。报告和
`note` 字段都会明确写出当前方案不能视为已证实最优。

`compare` 子命令并排展示**逐对象按权重降序放置**与**联合挑选**的实际
恢复结果，用于向值班员说明为什么不能简单地按权重顺序复制。

## 未入选原因

每个对象在 `object_reports` 中有明确状态：

- `already_mirrored`：块块齐备，零成本保住；
- `selected`：入选本次计划；
- `rejected / primary_bad_block`：依赖主盘疑似坏块且镜像无副本；
- `rejected / block_missing_everywhere`：主盘镜像都没有该块；
- `not_chosen / budget_insufficient`：对象本身可行，但本预算放不下，
  附带独立实写成本、计划内边际成本与预算剩余。

## 命令行用法

```sh
# 预览（在独立临时盘上生成场景，不接触真实归档）
python3 -I run_mirrorplan.py preview \
  --scenario examples/scenarios/small_optimal.json --workdir /tmp/drv

# 执行前重新核验；盘面变化时默认重规划，--strict 直接拒绝
python3 -I run_mirrorplan.py apply --plan /tmp/drv/plan.json --workdir /tmp/drv

# 仅从单镜像盘核验恢复（模拟主盘掉线）
python3 -I run_mirrorplan.py verify --plan /tmp/drv/plan.json --workdir /tmp/drv

# 对照逐权重放置与联合挑选
python3 -I run_mirrorplan.py compare \
  --scenario examples/scenarios/small_optimal.json --workdir /tmp/drv

# 回收含 0o000 模拟坏块的临时目录前恢复权限
python3 -I run_mirrorplan.py cleanup --workdir /tmp/drv
```

## HTTP 入口（接入 lithvault）

| 入口 | 说明 |
| --- | --- |
| `POST /api/mirror-plans` | 提交 `budget`、`exact_limit` 与 `[{version, weight}]`，返回 201 计划 |
| `POST /api/mirror-plans/{id}/apply` | 提交 `{strict: bool}`，重新核验后执行 |

块清单从元数据目录的 `version_blocks`/`blocks` 表读取，盘面由 `Volumes`
实测，预览与执行都走 `physical` 会话，与回收操作串行。计划保存在进程内，
服务重启后需重新预览。

## 验证

```sh
python3 -I run_tests.py            # 30 个单元/集成测试
python3 -I tests/property_checks.py  # 400 组随机实例对照暴力枚举
python3 -I examples/drift_walk.py  # 共享块场景的漂移重规划全链路
```

- 小样本 `small_optimal`：逐权重放置恢复 100，联合挑选经分支限界证实
  最优为 130，两者实际恢复结果不同。
- 共享块场景 `shared_drift`：预览后破坏主盘块并向镜像补块，严格模式
  拒绝、默认模式重规划执行，最后仅从单镜像盘核对恢复权重。
- 大批对象 `large_heuristic`：30 个对象走启发式，报告上界差距且不宣称最优。

## 模块划分

- `models.py`：盘面探测（valid/missing/corrupt/unreadable）、对象与请求校验；
- `solver.py`：精确 DFS、密度贪心、逐权重贪心、摊分分数上界；
- `planner.py`：预览构造、对象分类、原因标注、计划指纹与 JSON 序列化；
- `executor.py`：执行前重核验、漂移重规划、原子写入、恢复核验；
- `recovery.py`：主盘掉线视角的单镜像盘恢复核验；
- `scenario.py` / `examples/`：演练场景装载与物理盘构造；
- `lithvault_api.py` / `lithvault/web/mirror_plans.py`：HTTP 适配。
