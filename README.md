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
| `/api/usage`、`/api/heal` | 查询用量或提交 `digest`、`target` 修复指定位置。|
| `/api/reclaim`、`/api/reclaim/{id}/apply` | `POST` 预览回收或确认执行。|

冲突返回 `409`，范围错误返回 `416`，没有任何可信副本时返回 `503`。JSON 写入使用 `Content-Type: application/json`。

## 换机接管与回滚

`lithvault.backup` 以只读方式打开备份（`catalog.sqlite3` + `primary/` + `mirror/`）：目录走 SQLite 只读 URI，带 WAL 边车文件的元数据先复制到私有临时目录再复核，块文件只读并在每次探测时重算 SHA-256。构建、验证和回滚都不会改动原始备份。

```sh
# 1. 只读对比新旧两份备份，算出跨机所需字节、共享块和可接管检查点
python3 -m lithvault.migration plan --fresh NEW_BACKUP --older OLD_BACKUP --budget 1750 --point 换盘之前
# 2. 构建新容器（原子重命名，重复执行会归档上一次尝试）
python3 -m lithvault.migration build --fresh NEW_BACKUP --older OLD_BACKUP --dest NEW_VAULT --budget 1750 --point 换盘之前
# 3. 用新容器逐版本范围读取全部冻结对象
python3 -m lithvault.migration verify --dest NEW_VAULT
# 4. 验证通过后才开放写入，并记录保住与放弃的恢复点
python3 -m lithvault.migration accept --dest NEW_VAULT
# 额度不足时显式退到旧检查点并重新构建、验证、验收
python3 -m lithvault.migration rollback --older OLD_BACKUP --dest NEW_VAULT --point 冬季归档
```

块的来源分三类，分别计入计划：

- `local`：旧备份仍有校验通过副本，本地读取，不计跨机字节；旧、新两套都有的块记为共享并双面重算摘要（`shared_verification`）。
- `transfer`：只有新备份有副本，字节数计入 `budget`。若该副本只在新镜像盘上（主盘漏拷），标为单盘回退，构建时写入新主盘并同时补一份新镜像盘。
- `unavailable`：两套都没有可信副本，检查点不能完整接管，`plan` 会如实列出缺块；`--baseline fresh` 直接拒绝。

`--baseline auto`（默认）先尝试新备份最新活动检查点；额度不够时自动退到旧备份的活动检查点，并在 `preserved_points` / `abandoned_points` 中写明保住了哪些冻结视图、放弃了哪些以及各自字节代价。`--scope all` 保留整套元数据（含非冻结历史与删除标记），`--scope checkpoint` 只保留目标冻结点及其对象当前头。

`takeover-plan.json`、`verification.json`、`accept.json` 落在容器根目录，是验收凭据。服务以 `--takeover-writes` 启动时，每次写入都会重新检查这三份记录：没有接管计划（错挂目录）、未验证、未验收或只读挂载，一律返回 `409`；范围读取、巡检和恢复 ZIP 在验收前仍可执行，便于先确认检查点可读。`GET /api/takeover` 返回当前接管状态。

构建完成后 `python3 -m lithvault --data NEW_VAULT --takeover-writes` 即接管服务。

## 本地验证

```sh
python3 -m compileall -q lithvault
python3 examples/field_walk.py all
python3 examples/takeover_walk.py all
```

样例从 `测绘/北岭.bin`、`铸造/蓝晶.bin` 和 `测绘/旧轨.bin` 生成含重复块、独有块和跨版本历史的对象。`all` 可替换为 `.project-runtime.json` 中任一工作流编号。需要人工观察浏览器时，用 `python3 examples/field_walk.py seed --url http://127.0.0.1:8746` 可填充专门用于演练的空仓。

`examples/takeover_fixture.py` 生成真实的新旧两套备份：`A` 在两套之间换了版本，`C` 在新备份里被删除，新主盘漏拷两块，其中一块老备份仍有（共享、本地补齐），另一块只在新镜像盘上可验真（单盘回退、计跨机字节）。`examples/takeover_walk.py` 用同一组备份跑四个场景并把结果写入 `acceptance.json`：

- `budget`：额度充足，接管新检查点，记录实传字节、共享块双面核验、单盘回退补镜像与验收后写入；
- `fallback`：额度只能退到旧检查点，说明保住/放弃了哪些恢复点，实传为零；
- `rollback`：先接管新点再显式回滚到旧点，旧尝试目录归档保留；
- `mount`：错挂目录、未验证容器和未验收容器都拒绝写入，验收后才接收写入。

每个场景前后都对两套备份做全目录散列，确认原始备份未被改动。自动化测试套件暂缓。
