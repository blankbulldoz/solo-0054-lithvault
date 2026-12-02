# 砾仓 · 对象归档控制台

在一个本地归档仓内发布版本、固定恢复点、校验副本并审阅可释放空间。浏览器和 JSON API 共用 Python 存储引擎。

## 运行

需要 Python 3.11 或更高版本，使用标准库 SQLite、HTTP 和 ZIP。无需联网安装依赖。在项目根目录启动服务。

```sh
python3 -m lithvault --data .lithvault --port 8746
```

浏览器打开 `http://127.0.0.1:8746`。上传一个文件后，可冻结检查点、补齐镜像、查看巡检结果并下载恢复 ZIP。对象上限 8 MiB，每块不超过 256 KiB，单份恢复 ZIP 所覆盖的对象不超过 1024 个且合计逻辑大小不超过 32 MiB。归档键按原字符串识别，区分大小写。

默认仓根目录保存 `catalog.sqlite3`、`primary/` 和 `mirror/`。使用 `--primary` 和 `--mirror` 可将两份字节放在两个独立目录。也可用 `LITHVAULT_DATA`、`LITHVAULT_PRIMARY` 和 `LITHVAULT_MIRROR` 指定路径。归档目录仅由服务进程及受信任运维人员写入。

## HTTP 入口

| 对象 | 操作 |
| --- | --- |
| `/api/uploads` | `POST` 提交 `key`、`count` 新建会话。`GET /api/uploads/{id}` 返回会话接收情况。 |
| `/api/uploads/{id}/parts/{ordinal}` | `PUT` 按零起始序号提交原始字节。|
| `/api/uploads/{id}/publish`、`/abort` | `POST` 发布或中止。重复发布返回原版本号。 |
| `/api/objects`、`/api/objects/history?key=…` | `GET` 查询对象头和历史。|
| `/api/objects/content?key=…` | `GET` 下载，可指定 `version`、`start` 和 `end`。范围是半开字节区间，响应包含实际版本编号。|
| `/api/objects/remove` | `POST` 提交 `key`、`version` 写入删除标记。|
| `/api/checkpoints`、`/api/checkpoints/{id}` | 查询清单，或以 `POST /api/checkpoints` 提交 `name` 冻结。 |
| `/api/checkpoints/compare?before=…&after=…` | `GET` 比较冻结清单。同内容清单再发布与对象无变化分别呈现。|
| `/api/checkpoints/{id}/holds`、`/retire`、`/mirror` | `POST` 变更保留锁、退役或补齐镜像。保留锁提交 `name`、`enabled`。|
| `/api/checkpoints/{id}/scrub`、`/bundle` | `GET` 校验盘位或下载带独立清单的恢复 ZIP。|
| `/api/delta/old-media` | `POST` 提交 `checkpoint`、`out`、可选 `keys`，把旧检查点的完整对象导出为旧介质目录（含 `old-index.json`）。|
| `/api/delta/pack` | `POST` 提交 `before`、`after`、`old_media`、`out`、`cap`，规划两次检查点差量并写出多卷交付。|
| `/api/delta/verify` | `POST` 提交 `delivery`、可选 `old_media`、`incoming`，乱序收集卷并返回全部必需引用的核验报告（`ready` 表示可交付）。|
| `/api/delta/recover` | `POST` 提交 `delivery`、`old_media`、`out`、可选 `incoming`、`space_budget`；核完引用后物化目标检查点为新砾仓，缺口返回 `409` 与报告，超峰值预算返回 `413`。|
| `/api/usage`、`/api/heal` | 查询用量或提交 `digest`、`target` 修复指定位置。|
| `/api/reclaim`、`/api/reclaim/{id}/apply` | `POST` 预览回收或确认执行。|

冲突返回 `409`，范围错误返回 `416`，没有任何可信副本时返回 `503`。JSON 写入使用 `Content-Type: application/json`。

## 差量多卷交付与离线恢复

把两次检查点（`before` → `after`）之间的增量送往断网机房时，`lithvault.delta` 按**内容引用**而非单纯块差集规划：

- **旧介质**是此前运抵机房的若干**完整对象**目录（`old-index.json` + `objects/*.bin`，由 `export-old-media` 从旧检查点导出，可只导出部分键）。新检查点中若某对象字节与旧介质对象完全相同、只是分块边界变化，恢复端按新版本的块尺寸在旧对象上重新切片并逐块重算 SHA-256（`old-rechunk`），不运输任何字节；旧完整对象中恰好切得出的同摘要块（边界未变、跨对象共用）按偏移提取（`old-slice`）。
- 其余唯一块按摘要去重后装入**卷**（`vol-0001.lvol` …）。每个卷是自描述容器：`LTHVL001` 魔数 + 小端卷头长度 + JSON 卷头（含卷号、交付标识、硬上限、随卷索引条目 `digest/size/offset/length` 与索引摘要）+ 连续载荷。**硬上限按整个卷文件核算，卷头索引字节计入上限**：装箱时对每个候选块序列化预期卷头并核对完整帧长，索引放不下即换卷；单块连同索引仍超上限时直接报错。
- 交付目录另写 `delivery.json`（两次检查点的完整对象/块引用图、旧介质覆盖、每卷清单与 `block_location`、空间统计）。卷可**乱序到达**：恢复端扫描收到的目录（文件名任意），按卷头卷号重组并校验索引摘要与每块内容。
- 恢复端先 `verify`：逐对象逐块解析引用（旧介质偏移或某卷索引）并验摘要，给出 `ready`、`missing_volumes`、`unresolved`（含受影响对象键）与峰值空间口径。只有全部必需引用核完，`recover` 才在 `--out` 物化一个含目标检查点（保留原版本/检查点编号）的新砾仓并写 `recovery-receipt.json`；缺卷或块不可信时抛 `DeliveryIncomplete`（CLI 退出码 `3`、HTTP `409`）且不创建目标仓；`--space-budget` 按“收到卷副本 + 物化块仓”的保守峰值拦截（HTTP `413`）。

命令行（也可经 `/api/delta/*` 调用同一实现）：

```sh
# 1) 源仓导出旧检查点中的部分完整对象到旧介质
python3 -m lithvault.delta export-old-media --data .lithvault \
  --checkpoint 1 --out /media/old --keys '测绘/北岭.bin' '铸造/蓝晶.bin'
# 2) 规划两次检查点差量并按每卷 5600 字节硬上限装箱（索引计入）
python3 -m lithvault.delta pack --data .lithvault --before 1 --after 2 \
  --old-media /media/old --out /media/delivery --cap 5600
# 3) 机房侧：乱序卷放入 incoming/ 后核验（不就绪退出码 3）
python3 -m lithvault.delta verify --delivery /media/delivery \
  --old-media /media/old --incoming /media/incoming
# 4) 核完所有必需引用后物化目标检查点为新砾仓
python3 -m lithvault.delta recover --delivery /media/delivery \
  --old-media /media/old --incoming /media/incoming \
  --out /room/vault --space-budget 200000
```

`examples/field_walk.py delta` 用独立临时仓和真实 HTTP 发布构造两次检查点，断言：甲对象换边界不改字节（零运输）、乙沿用旧块且与丁共用新块 `S`、`S` 去重后独占卷 2 而两个引用对象的其余块分布在卷 1/3（跨卷共享）；卷文件逆序改名到达仍恢复成功；分别缺卷 3（仅乙受影响）与缺共享卷 2（乙、丁同时缺口）时拒绝交付且不落仓；峰值空间核算与预算拦截；以及每个卷文件（含索引）不超过上限。`tests/test_delta.py` 是同一组机制的无 HTTP 单测。

## 本地验证

```sh
python3 -m compileall -q lithvault
python3 examples/field_walk.py all
python3 -m unittest discover -s tests -v
```

样例从 `测绘/北岭.bin`、`铸造/蓝晶.bin` 和 `测绘/旧轨.bin` 生成含重复块、独有块和跨版本历史的对象。`all` 可替换为 `.project-runtime.json` 中任一工作流编号（含 `delta` 差量多卷交付与离线恢复）。需要人工观察浏览器时，用 `python3 examples/field_walk.py seed --url http://127.0.0.1:8746` 可填充专门用于演练的空仓。自动化测试套件暂缓；`tests/test_delta.py` 覆盖差量交付链路。
