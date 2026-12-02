# 砾仓 · 对象归档控制台

在一个本地归档仓内发布版本、固定恢复点、校验副本并审阅可释放空间。浏览器和 JSON API 共用 Python 存储引擎。

## 运行

需要 Python 3.11 或更高版本，使用标准库 SQLite、HTTP 和 ZIP。无需联网安装依赖。在项目根目录启动服务。

```sh
python3 -m lithvault --data .lithvault --port 8746
```

浏览器打开 `http://127.0.0.1:8746`。上传一个文件后，可冻结检查点、补齐镜像、查看巡检结果并下载恢复 ZIP。对象版本页的「成组发布」可把多个文件（例如空间索引与对应数据）组成一批，分块收齐后在同一事务中同批发布，冲突时页面会逐键说明占用来源并重试同一组。对象上限 8 MiB，每块不超过 256 KiB，单份恢复 ZIP 所覆盖的对象不超过 1024 个且合计逻辑大小不超过 32 MiB。归档键按原字符串识别，区分大小写。

默认仓根目录保存 `catalog.sqlite3`、`primary/` 和 `mirror/`。使用 `--primary` 和 `--mirror` 可将两份字节放在两个独立目录。也可用 `LITHVAULT_DATA`、`LITHVAULT_PRIMARY` 和 `LITHVAULT_MIRROR` 指定路径。归档目录仅由服务进程及受信任运维人员写入。

## HTTP 入口

| 对象 | 操作 |
| --- | --- |
| `/api/uploads` | `POST` 提交 `key`、`count` 新建会话。`GET /api/uploads/{id}` 返回会话接收情况。 |
| `/api/uploads/{id}/parts/{ordinal}` | `PUT` 按零起始序号提交原始字节。|
| `/api/uploads/{id}/publish`、`/abort` | `POST` 发布或中止。重复发布返回原版本号。 |
| `/api/groups` | `POST` 提交 `sessions`（开放会话 id 列表，可选 `name` 与客户端 `id`）把多个会话组成发布组，用于空间索引与对应数据等同批对象；`GET /api/groups/{id}` 查看组状态、回执和各成员接收/对象头情况。 |
| `/api/groups/{id}/publish`、`/cancel` | `POST` 整组在一个元数据事务内同批发布；已完成组重试回放首次回执（`replayed: true`，不重复生成版本）。`/cancel` 只解除组绑定，保留各会话已收块，会话仍可单对象发布。 |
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

成组发布保证整组原子可见：组内每个会话都收齐、块在主盘可校验，且会话打开时绑定的对象头仍是当前头时，所有版本才在同一个元数据事务中写入并同时切换对象头；两个会话引用同一摘要块时只登记和探测一次。任一条件不满足，整组拒绝且不产生新版本——各会话保持开放、已接收的序号块仍可查询，各原对象头（包括被竞争发布换代的历史版本）仍可用 `version` 显式读取。重试已完成的组返回保存的首次回执；重试从未完成、但其键已被后来的单对象发布或另一个组占用的组时返回 `409`，响应带 `code: "group_keys_occupied"`，`details.problems` 逐键给出 `base`、`current` 和 `occupant`（`group` 指组 id、`upload` 指会话 id、`remove` 指删除标记），可据此区分两种重试结局。其他组校验失败使用 `code: "group_not_ready"`，问题码包括 `parts_incomplete`、`session_closed`、`block_unavailable`、`head_changed`。

## 本地验证

```sh
python3 -m compileall -q lithvault
python3 examples/field_walk.py all
```

样例从 `测绘/北岭.bin`、`铸造/蓝晶.bin` 和 `测绘/旧轨.bin` 生成含重复块、独有块和跨版本历史的对象。`all` 可替换为 `.project-runtime.json` 中任一工作流编号。`group` 工作流用独立临时仓和真实 HTTP 覆盖成组发布：未收齐会话整组拒绝、两个会话共享同一块、组内收齐后某个对象头被独立单对象发布竞争换代、失败后会话与原头保留、旧组重试指认后来占用键的另一个组、已完成组重试回放原回执，以及成组读者按当前头和回执固定版本读取。需要人工观察浏览器时，用 `python3 examples/field_walk.py seed --url http://127.0.0.1:8746` 可填充专门用于演练的空仓。自动化测试套件暂缓。
