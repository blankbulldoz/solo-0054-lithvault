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
| `/api/legacy/manifests`、`/api/legacy/batches` | `POST` 签收旧 SHA-512 清单（或批量签收）；`GET` 列出清单，可按 `key` 过滤。|
| `/api/legacy/manifests/{id}` | `GET` 取回签收单、当时有序块顺序与逐序号收件报告（重传/复用/重复引用）。|
| `/api/legacy/manifests/{id}/parts/{ordinal}` | `PUT` 按零起始序号提交原始块，服务端按清单绑定的 SHA-512 与长度核验。|
| `/api/legacy/blocks/{sha512}` | `PUT` 按旧摘要提交块；一次投递覆盖所有清单中引用该摘要的序号。|
| `/api/legacy/manifests/{id}/publish`、`/abort`、`/credential` | `POST` 发布整对象（重试返回同一凭据）、中止清单；`GET` 取发布凭据。|
| `/api/legacy/credentials/verify`、`/api/legacy/credentials/{id}` | `POST` 复验凭据（对照目录与盘上字节重算双摘要）；`GET` 取已存凭据。|

冲突返回 `409`，范围错误返回 `416`，没有任何可信副本时返回 `503`。JSON 写入使用 `Content-Type: application/json`。

## 旧归档兼容通道（SHA-512 旧身份 · SHA-256 新去重）

外部归档端只保存旧块的 SHA-512 摘要和长度。`lithvault.legacy` 在不改动原有上传链路的前提下新增一条兼容通道：

- **清单签收不可变**：`POST /api/legacy/manifests` 提交 `{key, blocks:[{digest|sha512, size|length}, ...]}`，数组顺序即签收当时的块顺序（也接受显式连续 `ordinal`）。服务端归一化校验 128 位 SHA-512 与长度（每块 ≤256 KiB、整对象 ≤8 MiB、≤256 序号），计算清单内容指纹并落库 `legacy_manifests`/`legacy_manifest_entries`，返回含 `ack_digest` 的签收单。相同内容或相同 `client_ref` 的重试返回同一清单（`idempotent:true`）；已签收顺序没有任何改写入口。
- **双身份收件**：块字节先按旧 SHA-512 身份核验（摘要与长度任一不符即 `409`，响应 `details` 带期望/实际摘要，损坏字节不入库），再计算新仓 SHA-256 并按既有 `前两位/完整摘要` 布局落盘、登记 `blocks`。`legacy_identities` 保存 `SHA-512 ↔ SHA-256 + 长度` 的一一绑定；新仓始终按 SHA-256 去重。同一旧摘要在不同序号重复引用时只有一个唯一块：按序号投递或按 `/api/legacy/blocks/{sha512}` 投递都能覆盖全部引用序号。
- **重传与复用清单**：`GET /api/legacy/manifests/{id}` 的 `report` 给出每个序号的状态（`verified`/`reusable`/`missing`/`retransmit`）、`retransmit_blocks`（去重到旧摘要并列出受影响序号与原因 `not_received`/`sha512_mismatch`/`copy_corrupt`/`copy_missing`）、`reusable_blocks`（双身份已绑定且主盘核验有效、无需再传）和 `repeated_references`。签收后到发布前可任意重试；已验证块与暂存块同样进入回收可达根，不会被中途回收。
- **发布与可复验凭据**：全部序号就绪后 `POST .../publish` 在一个元数据事务内调用既有版本形成逻辑，按新 SHA-256 有序清单创建新版本（重复引用保留为同摘要的多个 `version_blocks` 行），更新对象头；未就绪返回 `409` 且 `details.report` 就是重传清单，旧头不变。发布结果凭据包含清单指纹、版本号与 `previous_version`/`updated`、逐序号 `old_sha512 → new_sha256` 映射、版本签名、有序映射默克尔根 `order_root`、唯一块根 `block_root` 和 `credential_digest` 摘要链。重复发布原样返回同一凭据。
- **复验**：`POST /api/legacy/credentials/verify` 提交凭据（或 `{credential}` 包装）即对照本仓清单顺序、版本块顺序、身份绑定、块登记和主盘字节（并重算 SHA-512）出具 `{valid, checks, problems}`；离线可用 `python3 -m lithvault.legacy verify 凭据.json [--data 仓根]`，`status <清单id> --data …` 查看签收状态。

三种要求情形的可执行说明在 `examples/legacy_walk.py`（独立临时仓 + 真实 HTTP）：

```sh
python3 examples/legacy_walk.py all        # duplicate / corruption / update
python3 -m unittest discover -s tests -v  # tests/test_legacy.py 覆盖同一机制
```

`duplicate` 演示同一旧块在序号 0/2 重复、一次按摘要投递覆盖两处、前驱批次建立的身份使另一块零传输复用，发布为 4 序号引用 3 个 SHA-256 块；`corruption` 演示等长损坏块被 SHA-512 拒绝、发布闸门给出唯一重传块、正确重传后发布，以及盘上副本损坏经重传原子修复；`update` 演示同键两版的 `previous_version` 关联、发布重试幂等、当前头切换与旧清单顺序/旧凭据长期可追溯复验。

## 本地验证

```sh
python3 -m compileall -q lithvault
python3 examples/field_walk.py all
python3 examples/legacy_walk.py all
python3 -m unittest discover -s tests -v
```

样例从 `测绘/北岭.bin`、`铸造/蓝晶.bin` 和 `测绘/旧轨.bin` 生成含重复块、独有块和跨版本历史的对象。`all` 可替换为 `.project-runtime.json` 中任一工作流编号（`legacy-channel` 对应旧归档兼容通道的重复引用、单块损坏与同键更新演练）。需要人工观察浏览器时，用 `python3 examples/field_walk.py seed --url http://127.0.0.1:8746` 可填充专门用于演练的空仓。自动化测试套件见 `tests/`（`tests/test_legacy.py` 覆盖兼容通道）。
