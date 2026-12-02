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
| `/api/reclaim/{id}/credential` | `GET` 导出该预览的回收凭据与交接材料 JSON。|

冲突返回 `409`，范围错误返回 `416`，没有任何可信副本时返回 `503`。JSON 写入使用 `Content-Type: application/json`。

## 离线复核回收凭据

回收凭据把预览所用的目录状态和盘面清单各算出一个校验值，候选块组成默克尔根；这些校验值经可信渠道交接后，值班员没有原仓也能复核交接材料：重算候选版本、候选块和每盘可释放字节，材料缺一条保护引用或一个物理位置都会被拒绝。

```sh
python3 -m lithvault.credential verify 交接.json          # 整批复核
python3 -m lithvault.credential extract 交接.json 块摘要 > 证据.json
python3 -m lithvault.credential block 证据.json            # 同事单独复核争议块
```

## 本地验证

```sh
python3 -m compileall -q lithvault
python3 examples/field_walk.py all
```

样例从 `测绘/北岭.bin`、`铸造/蓝晶.bin` 和 `测绘/旧轨.bin` 生成含重复块、独有块和跨版本历史的对象。`all` 可替换为 `.project-runtime.json` 中任一工作流编号。需要人工观察浏览器时，用 `python3 examples/field_walk.py seed --url http://127.0.0.1:8746` 可填充专门用于演练的空仓。自动化测试套件暂缓。
