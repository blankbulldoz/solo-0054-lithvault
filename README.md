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
| `/api/checkpoints/{id}/retire-requests` | `GET` 查询退役申请，`POST` 提交 `initiator`、`reason` 登记外部退役申请。|
| `/api/merges`、`/api/merges/{id}` | `POST` 以 `base`、`left`、`right`、`name` 生成三方合成预览；`GET` 列出或读取逐键预览。|
| `/api/merges/{id}/resolve` | `POST` 提交 `key`、`side`（`left`/`right`）、`reason` 人工解决一个冲突。|
| `/api/merges/{id}/confirm` | `POST` 提交 `confirmed_by`（可选 `resolutions` 数组）确认合成并冻结为新检查点。|
| `/api/merges/{id}/report` | `GET` 导出版本依据清单，含三个源检查点、退役申请和每个键的选择依据。|

冲突返回 `409`，范围错误返回 `416`，没有任何可信副本时返回 `503`。JSON 写入使用 `Content-Type: application/json`。

## 本地验证

```sh
python3 -m compileall -q lithvault
python3 examples/field_walk.py all
```

样例从 `测绘/北岭.bin`、`铸造/蓝晶.bin` 和 `测绘/旧轨.bin` 生成含重复块、独有块和跨版本历史的对象。`all` 可替换为 `.project-runtime.json` 中任一工作流编号。需要人工观察浏览器时，用 `python3 examples/field_walk.py seed --url http://127.0.0.1:8746` 可填充专门用于演练的空仓。自动化测试套件暂缓。

`merge` 工作流用同一组三个检查点验证：删除与修改冲突、相同字节但分块方式不同、预览后另一组人申请退役导致确认被拒、重新预览并人工选择后合成、源检查点退役与常规回收之后合成点仍独立可读，并核对最终版本号与下载字节。
