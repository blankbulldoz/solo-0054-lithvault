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
| `/api/uploads` | `POST` 提交 `key`、`count` 新建会话；可附 `size`、`file_name` 与逐块清单 `chunks`（每项为 SHA-256 十六进制或 `{digest,size}`），清单绑定文件内容；`inherit` 可从开放会话复制与新清单一致的已验真块进度并锚定当前对象头。`GET` 列出会话，`?status=open` 筛选；`GET /api/uploads/{id}` 返回逐块验真状态、缺失序号、已收字节与对象头代际。 |
| `/api/uploads/{id}/parts/{ordinal}` | `PUT` 按零起始序号提交原始字节。会话登记清单后，摘要与清单不符的块在写盘前返回 `409`；同位置同内容原样重传返回 `duplicate:true`。|
| `/api/uploads/{id}/publish`、`/abort` | `POST` 发布或中止。重复发布返回原版本号。会话基线对象头已被换代时发布返回 `409`，旧会话不能覆盖新头，需基于当前头另开会话。 |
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

## 断点续传

上传按 256 KiB 分块，建会话时浏览器对每个切片计算 SHA-256 并把清单交给服务端。续传规则：

- **应答丢失不等于块丢失**：每块在一个元数据事务里完成写盘与进度登记，再返回回执。页面重开后从 `GET /api/uploads` 找到开放会话，`GET /api/uploads/{id}` 的 `verified_ordinals` 即服务端已验真的块；续传循环只发送 `missing_ordinals`，已验真块不重发。请求异常时先回查会话，若块已验真同样跳过。
- **选错文件不污染原会话**：重选文件后浏览器重算逐块摘要并与会话清单比对，任一摘要不同（含同名同大小、只改一个未上传中间块）即在本地阻止接入；即使强行 PUT，服务端也在写盘前按清单返回 `409`，会话快照、`upload_parts` 与块盘均不变。
- **旧会话不盖新对象头**：会话记录建时对象头 `base`；发布时若当前头已变化返回 `409` 并给出基线与当前版本号。工作台提供“基于最新对象头新开会话并继承已验真块”：新会话锚定当前头，仅复制与新清单摘要一致的进度，内容相同的块不重传。
- **可见的缺口与代价**：工作台列出每块字节区间 `[start,end)`、已验真/待补块数与字节、对象头代际；补传时实时统计请求体发送字节（含重试）、尝试次数、等待时长与速率，并区分“请求体流量”和“会话已验真字节”。

自动化演示（独立临时仓与真实 HTTP，含应答丢失的裸套接字注入、错文件前后会话比对、换代行为、有序下载与补传量核对）：

```sh
python3 examples/resume_walk.py
node examples/check_resume_logic.mjs
```

## 本地验证

```sh
python3 -m compileall -q lithvault
python3 examples/field_walk.py all
```

`field_walk.py` 的 `resume` 流程覆盖清单拒绝、头换代 409 与继承续传。样例从 `测绘/北岭.bin`、`铸造/蓝晶.bin` 和 `测绘/旧轨.bin` 生成含重复块、独有块和跨版本历史的对象。`all` 可替换为 `.project-runtime.json` 中任一工作流编号（含 `resume`）。需要人工观察浏览器时，用 `python3 examples/field_walk.py seed --url http://127.0.0.1:8746` 可填充专门用于演练的空仓。自动化测试套件暂缓。
