"""旧归档兼容通道：SHA-512 旧清单双身份收件与可复验发布凭据。

外部归档端只保存旧块的 SHA-512 摘要和长度。本模块在新仓内增加一条兼容通道：

1. 旧清单（有序块引用）先**签收**：按签收当时的块顺序原样落库，内容指纹
   去重，重复签收（含超时重试）返回同一份签收凭证，顺序永不改写。
2. 收件时同时核验旧方 SHA-512 身份（摘要 + 长度），并计算新仓 SHA-256
   身份；真实字节仍按 ``前两位 SHA-256/完整 SHA-256`` 落盘，新仓继续按
   SHA-256 去重。``legacy_identities`` 保存两套身份的一一绑定。
3. 同一份旧摘要在不同块序号重复引用时只对应一个唯一内容块：按序号投递或
   按旧摘要投递都能覆盖全部引用；已绑定且盘上可信的块标记为可复用。
4. 发布前给出逐序号状态与“必须重传 / 已验证可复用”清单；全部就绪后在一个
   元数据事务内形成新仓有序版本（重复引用保留为多个版本块行），并出具带
   摘要链与默克尔根的发布凭据。发布重试原样返回同一凭据。
5. 凭据可在线对照本仓目录与盘上字节复验，也可用
   ``python3 -m lithvault.legacy verify 凭据.json`` 做自洽复验。
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone

from .catalog import records
from .config import BLOCK_LIMIT, OBJECT_LIMIT, PART_LIMIT
from .errors import Conflict, Missing, VaultError
from .identity import digest, fingerprint, key_name, token
from .versioning import head, write_version

CREDENTIAL_FORMAT = 1
CREDENTIAL_KIND = 'lithvault-legacy-publication'
OLD_ALGORITHM = 'sha512'
OLD_DIGEST_RE = re.compile(r'[a-f0-9]{128}')
NEW_DIGEST_RE = re.compile(r'[a-f0-9]{64}')


# ---------------------------------------------------------------- 基础工具

def now_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def sha512_hex(data):
    return hashlib.sha512(data).hexdigest()


def old_digest_value(value):
    """归一化并校验旧方 SHA-512 摘要（128 位十六进制，接受大写）。"""
    if not isinstance(value, str):
        raise VaultError('旧块摘要必须是 SHA-512 十六进制字符串')
    normalized = value.strip().lower()
    if not OLD_DIGEST_RE.fullmatch(normalized):
        raise VaultError('旧块摘要必须是 128 位 SHA-512 十六进制（小写）')
    return normalized


def new_digest_value(value):
    if not isinstance(value, str) or not NEW_DIGEST_RE.fullmatch(value.strip().lower()):
        raise VaultError('新仓块摘要必须是小写 SHA-256（64 位十六进制）')
    return value.strip().lower()


def as_int(value, label):
    if isinstance(value, bool):
        raise VaultError(f'{label}必须是整数')
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r'-?[0-9]+', value.strip()):
        return int(value.strip())
    raise VaultError(f'{label}必须是整数')


def as_positive_int(value, label):
    number = as_int(value, label)
    if number <= 0:
        raise VaultError(f'{label}必须是正整数')
    return number


def _field(obj, names, default=None):
    for name in names:
        if name in obj and obj[name] is not None:
            return obj[name]
    return default


def merkle_root(leaves):
    """对任意可指纹化条目做确定性 SHA-256 默克尔根（奇数层复制末节点）。"""
    if not leaves:
        return fingerprint([])
    level = [fingerprint(leaf) for leaf in leaves]
    while len(level) > 1:
        following = []
        for index in range(0, len(level), 2):
            left = level[index]
            right = level[index + 1] if index + 1 < len(level) else level[index]
            following.append(digest((left + right).encode('ascii')))
        level = following
    return level[0]


def credential_digest(package):
    """凭据除自身摘要外的规范化指纹，构成可复验的摘要链。"""
    sealed = {key: value for key, value in package.items() if key != 'credential_digest'}
    return fingerprint(sealed)


def manifest_fingerprint(key, algorithm, entries):
    """签收清单的内容指纹：键、旧算法与签收当时的有序块序列。"""
    return fingerprint({
        'channel': 'lithvault-legacy',
        'kind': 'manifest-signoff',
        'key': key,
        'algorithm': algorithm,
        'order': [[entry['ordinal'], entry['old_digest'], entry['size']] for entry in entries],
    })


# ---------------------------------------------------------------- 清单解析

def parse_manifest(payload):
    """把旧方清单的多种常见字段写法归一化为严格的有序条目。"""
    if not isinstance(payload, dict):
        raise VaultError('旧清单必须是 JSON 对象')
    if isinstance(payload.get('manifest'), dict) and not any(
            key in payload for key in ('key', 'blocks', 'entries', 'parts')):
        return parse_manifest(payload['manifest'])
    key = key_name(_field(payload, ('key', 'object_key', 'object', 'name', 'archive_key')))

    algorithm_raw = _field(payload, ('algorithm', 'digest_algorithm', 'hash_algorithm',
                                      'old_algorithm'), OLD_ALGORITHM)
    if not isinstance(algorithm_raw, str):
        raise VaultError('旧摘要算法声明无效')
    algorithm = algorithm_raw.strip().lower().replace('-', '').replace('_', '')
    if algorithm != OLD_ALGORITHM:
        raise VaultError('兼容通道仅接收旧方 SHA-512 摘要清单')

    raw_blocks = _field(payload, ('blocks', 'entries', 'parts', 'chunks', 'manifest_blocks', 'items'))
    if not isinstance(raw_blocks, list):
        raise VaultError('旧清单必须包含有序块列表 blocks')
    if len(raw_blocks) > PART_LIMIT:
        raise VaultError(f'单个旧清单块数量不能超过 {PART_LIMIT}')

    parsed = []
    explicit_ordinal = False
    for index, item in enumerate(raw_blocks):
        if not isinstance(item, dict):
            raise VaultError(f'第 {index} 个旧块条目必须是对象')
        old_digest = old_digest_value(_field(item, (
            'digest', 'sha512', 'old_digest', 'hash', 'sha512_digest', 'old_sha512')))
        size = as_positive_int(_field(item, ('size', 'length', 'bytes', 'byte_length',
                                             'block_size', 'len')), '旧块长度')
        if size > BLOCK_LIMIT:
            raise VaultError(f'旧块 {old_digest[:12]}… 大小超过每块 256 KiB 上限')
        ordinal = index
        ordinal_value = _field(item, ('ordinal', 'index', 'seq', 'position', 'order'))
        if ordinal_value is not None:
            ordinal = as_int(ordinal_value, '块序号')
            explicit_ordinal = True
        parsed.append({'ordinal': ordinal, 'old_digest': old_digest, 'size': size})

    if explicit_ordinal:
        parsed.sort(key=lambda entry: entry['ordinal'])
        if [entry['ordinal'] for entry in parsed] != list(range(len(parsed))):
            raise VaultError('旧清单块序号必须从 0 开始连续且互不重复')
    else:
        for index, entry in enumerate(parsed):
            entry['ordinal'] = index

    total_bytes = sum(entry['size'] for entry in parsed)
    if total_bytes > OBJECT_LIMIT:
        raise VaultError('旧对象合计逻辑大小超过 8 MiB 上限')

    client_ref = _field(payload, ('manifest_id', 'client_ref', 'receipt_id', 'ref', 'old_manifest_id'))
    if client_ref is not None:
        if not isinstance(client_ref, str) or not client_ref.strip() or len(client_ref) > 128:
            raise VaultError('客户端清单编号必须是 1 至 128 字符的字符串')
        client_ref = client_ref.strip()

    base_version = _field(payload, ('base_version', 'expected_version', 'base', 'base_head'))
    if base_version is not None:
        base_version = as_int(base_version, '基线版本')
        if base_version < 0:
            raise VaultError('基线版本号无效')

    return {'key': key, 'algorithm': OLD_ALGORITHM, 'entries': parsed,
            'total_bytes': total_bytes, 'client_ref': client_ref, 'base_version': base_version}


# ---------------------------------------------------------------- 读取与状态

def _manifest_row(db, manifest_id):
    row = db.execute('SELECT * FROM legacy_manifests WHERE id=?', (manifest_id,)).fetchone()
    if not row:
        raise Missing('旧清单不存在或签收编号有误')
    return dict(row)


def _entries(db, manifest_id):
    return records(db.execute(
        'SELECT ordinal, old_digest, size FROM legacy_manifest_entries '
        'WHERE manifest=? ORDER BY ordinal', (manifest_id,)))


def _receipt(row, entries):
    order = [{'ordinal': entry['ordinal'], 'old_digest': entry['old_digest'], 'size': entry['size']}
             for entry in entries]
    ack_digest = fingerprint({'manifest_id': row['id'], 'fingerprint': row['fingerprint'],
                              'signed_at': row['created_at']})
    return {
        'manifest_id': row['id'],
        'client_ref': row['client_ref'],
        'key': row['key'],
        'algorithm': 'sha512',
        'old_algorithm': 'SHA-512',
        'new_algorithm': 'SHA-256',
        'count': row['count'],
        'total_bytes': row['total_bytes'],
        'fingerprint': row['fingerprint'],
        'base_version': row['base_version'],
        'signed_at': row['created_at'],
        'order': order,
        'ack_digest': ack_digest,
    }


def _bucket(buckets, old_digest, entry, **extra):
    bucket = buckets.get(old_digest)
    if bucket is None:
        bucket = {'old_digest': old_digest, 'size': entry['size'], 'ordinals': [], **extra}
        buckets[old_digest] = bucket
    bucket['ordinals'].append(entry['ordinal'])
    return bucket


def build_report(db, volumes, manifest_id, entries=None):
    """逐序号核对双身份与盘上可信状态，汇总重传/复用/重复引用。"""
    if entries is None:
        entries = _entries(db, manifest_id)

    order_status = []
    verified = {}
    reusable = {}
    retransmit = {}
    ready_ordinals = []

    for entry in entries:
        old_digest = entry['old_digest']
        item = {'ordinal': entry['ordinal'], 'old_digest': old_digest, 'size': entry['size'],
                'state': 'missing', 'reason': 'not_received'}
        identity = db.execute('SELECT new_digest,size FROM legacy_identities WHERE old_digest=?',
                              (old_digest,)).fetchone()
        reception = db.execute(
            'SELECT state,new_digest,last_error FROM legacy_receptions '
            'WHERE manifest=? AND ordinal=?', (manifest_id, entry['ordinal'])).fetchone()

        if identity:
            new_digest = identity['new_digest']
            item['new_digest'] = new_digest
            probe = volumes.probe('primary', new_digest)
            item['primary'] = probe.state
            mirror = volumes.probe('mirror', new_digest)
            item['mirror'] = mirror.state
            if probe.state == 'valid':
                self_received = (reception is not None and reception['state'] == 'verified'
                                 and reception['new_digest'] == new_digest)
                if self_received:
                    item['state'] = 'verified'
                    _bucket(verified, old_digest, entry, new_digest=new_digest)
                else:
                    item['state'] = 'reusable'
                    _bucket(reusable, old_digest, entry, new_digest=new_digest)
                ready_ordinals.append(entry['ordinal'])
            else:
                item['state'] = 'retransmit'
                item['reason'] = f'copy_{probe.state}'
                _bucket(retransmit, old_digest, entry, new_digest=new_digest,
                        reason=item['reason'])
        elif reception is not None and reception['state'] == 'corrupt':
            item['state'] = 'retransmit'
            item['reason'] = 'sha512_mismatch'
            item['last_error'] = reception['last_error']
            _bucket(retransmit, old_digest, entry, reason='sha512_mismatch')
        else:
            _bucket(retransmit, old_digest, entry, reason='not_received')

        order_status.append(item)

    reference_count = {}
    for entry in entries:
        reference_count[entry['old_digest']] = reference_count.get(entry['old_digest'], 0) + 1
    repeated = []
    for old_digest, count in reference_count.items():
        if count <= 1:
            continue
        identity = db.execute('SELECT new_digest FROM legacy_identities WHERE old_digest=?',
                              (old_digest,)).fetchone()
        repeated.append({
            'old_digest': old_digest,
            'new_digest': identity['new_digest'] if identity else None,
            'ordinals': [entry['ordinal'] for entry in entries if entry['old_digest'] == old_digest],
        })
    repeated.sort(key=lambda item: item['ordinals'][0])

    def sorted_buckets(buckets):
        return sorted(buckets.values(), key=lambda bucket: (bucket['ordinals'][0], bucket['old_digest']))

    return {
        'complete': len(ready_ordinals) == len(entries),
        'ordinal_count': len(entries),
        'unique_old_blocks': len(reference_count),
        'ready_ordinals': sorted(ready_ordinals),
        'order': order_status,
        'verified_blocks': sorted_buckets(verified),
        'reusable_blocks': sorted_buckets(reusable),
        'retransmit_blocks': sorted_buckets(retransmit),
        'repeated_references': repeated,
    }


def manifest_view(db, volumes, manifest_id):
    row = _manifest_row(db, manifest_id)
    entries = _entries(db, manifest_id)
    report = build_report(db, volumes, manifest_id, entries)
    credential_row = db.execute('SELECT package FROM legacy_credentials WHERE manifest=?',
                                 (manifest_id,)).fetchone()
    return {
        'id': manifest_id,
        'manifest_id': manifest_id,
        'client_ref': row['client_ref'],
        'key': row['key'],
        'algorithm': row['algorithm'],
        'old_algorithm': 'SHA-512',
        'new_algorithm': 'SHA-256',
        'count': row['count'],
        'total_bytes': row['total_bytes'],
        'fingerprint': row['fingerprint'],
        'base_version': row['base_version'],
        'status': row['status'],
        'created_at': row['created_at'],
        'published_at': row['published_at'],
        'receipt': _receipt(row, entries),
        'entries': report['order'],
        'report': report,
        'credential': json.loads(credential_row['package']) if credential_row else None,
    }


def manifest_detail(db, volumes, manifest_id):
    return manifest_view(db, volumes, manifest_id)


def list_manifests(db, key=None):
    sql = ('SELECT m.*, '
           '(SELECT count(*) FROM legacy_manifest_entries e WHERE e.manifest=m.id) AS entry_count, '
           '(SELECT count(*) FROM legacy_credentials c WHERE c.manifest=m.id) AS credential_count '
           'FROM legacy_manifests m')
    params = []
    if key is not None:
        sql += ' WHERE m.key=?'
        params.append(key_name(key))
    sql += ' ORDER BY m.created_at DESC, m.id DESC'
    return records(db.execute(sql, params))


# ---------------------------------------------------------------- 清单签收

def sign_manifest(db, volumes, payload):
    """签收一份旧清单；相同内容（或相同客户端编号）的重试返回原签收单。"""
    parsed = parse_manifest(payload)
    fp = manifest_fingerprint(parsed['key'], parsed['algorithm'], parsed['entries'])

    existing = db.execute('SELECT * FROM legacy_manifests WHERE fingerprint=?', (fp,)).fetchone()
    if existing is not None:
        if parsed['client_ref'] and existing['client_ref'] and parsed['client_ref'] != existing['client_ref']:
            raise Conflict('相同清单内容已绑定另一个客户端清单编号')
        view = manifest_view(db, volumes, existing['id'])
        view['created'] = False
        view['idempotent'] = True
        return view

    if parsed['client_ref']:
        ref_row = db.execute('SELECT fingerprint FROM legacy_manifests WHERE client_ref=?',
                             (parsed['client_ref'],)).fetchone()
        if ref_row is not None and ref_row['fingerprint'] != fp:
            raise Conflict('该客户端清单编号已用于另一份内容不同的旧清单')

    manifest_id = token()
    created_at = now_iso()
    try:
        db.execute(
            'INSERT INTO legacy_manifests(id,client_ref,key,algorithm,count,total_bytes,'
            'fingerprint,base_version,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (manifest_id, parsed['client_ref'], parsed['key'], parsed['algorithm'],
             len(parsed['entries']), parsed['total_bytes'], fp, parsed['base_version'],
             'signed', created_at))
        db.executemany(
            'INSERT INTO legacy_manifest_entries(manifest,ordinal,old_digest,size) VALUES(?,?,?,?)',
            [(manifest_id, entry['ordinal'], entry['old_digest'], entry['size'])
             for entry in parsed['entries']])
    except sqlite3.IntegrityError:
        # 并发或重试下指纹/客户端编号唯一约束冲突：回读已签收的同一份清单。
        row = db.execute('SELECT id FROM legacy_manifests WHERE fingerprint=?', (fp,)).fetchone()
        if row is None and parsed['client_ref']:
            row = db.execute('SELECT id FROM legacy_manifests WHERE client_ref=?',
                             (parsed['client_ref'],)).fetchone()
        if row is None:
            raise
        view = manifest_view(db, volumes, row['id'])
        view['created'] = False
        view['idempotent'] = True
        return view

    view = manifest_view(db, volumes, manifest_id)
    view['created'] = True
    view['idempotent'] = False
    return view


def sign_batch(db, volumes, payload):
    """批量签收：{manifests: [...]}，逐项复用同一签收幂等语义。"""
    if not isinstance(payload, dict) or not isinstance(payload.get('manifests'), list):
        raise VaultError('批量签收需要 {"manifests": [旧清单, ...]}')
    if not payload['manifests'] or len(payload['manifests']) > 256:
        raise VaultError('批量清单数量需在 1 至 256 之间')
    signed = [sign_manifest(db, volumes, item) for item in payload['manifests']]
    return {'count': len(signed), 'manifests': signed}


def abort_manifest(db, manifest_id):
    row = _manifest_row(db, manifest_id)
    if row['status'] == 'published':
        raise Conflict('已发布的旧清单不能中止；其发布凭据仍然有效')
    if row['status'] == 'aborted':
        return {'manifest_id': manifest_id, 'status': 'aborted', 'idempotent': True}
    db.execute("UPDATE legacy_manifests SET status='aborted' WHERE id=?", (manifest_id,))
    # 撤销暂存收件对回收的根保护；清单顺序与身份绑定仍保留用于追溯。
    db.execute('DELETE FROM legacy_receptions WHERE manifest=?', (manifest_id,))
    return {'manifest_id': manifest_id, 'status': 'aborted'}


# ---------------------------------------------------------------- 双身份收件

def _bind_verified_bytes(db, volumes, old_digest, expected_size, payload, first_manifest=None):
    """核验旧 SHA-512 身份后登记新 SHA-256 身份并把字节放到新仓盘位。"""
    if not isinstance(payload, (bytes, bytearray)):
        raise VaultError('块请求体必须是原始字节')
    payload = bytes(payload)
    if expected_size is not None and len(payload) != expected_size:
        raise Conflict(
            f'块长度不符：清单声明 {expected_size} 字节，实际收到 {len(payload)} 字节',
            details={'reason': 'length_mismatch', 'old_digest': old_digest,
                     'expected_size': expected_size, 'actual_size': len(payload)})

    actual_old = sha512_hex(payload)
    if actual_old != old_digest:
        raise Conflict(
            '旧块 SHA-512 核验失败：数据损坏或传输不完整，必须按旧摘要重传该块',
            details={'reason': 'sha512_mismatch', 'old_digest': old_digest,
                     'expected_sha512': old_digest, 'actual_sha512': actual_old,
                     'size': len(payload)})

    new_digest = digest(payload)
    identity = db.execute('SELECT new_digest,size FROM legacy_identities WHERE old_digest=?',
                          (old_digest,)).fetchone()
    if identity is not None:
        if identity['new_digest'] != new_digest:
            raise Conflict('同一旧 SHA-512 摘要已绑定不同的新 SHA-256 内容，拒绝收件')
        if identity['size'] != len(payload):
            raise Conflict('同一旧摘要登记的长度与本次内容不一致')
    else:
        conflicting = db.execute('SELECT old_digest FROM legacy_identities WHERE new_digest=?',
                                 (new_digest,)).fetchone()
        if conflicting is not None:
            raise Conflict('该 SHA-256 内容已绑定另一个旧 SHA-512 身份，身份映射冲突')
        db.execute('INSERT OR IGNORE INTO blocks(digest,size) VALUES(?,?)',
                   (new_digest, len(payload)))
        db.execute(
            'INSERT INTO legacy_identities(old_digest,new_digest,size,first_manifest,created_at) '
            'VALUES(?,?,?,?,?)',
            (old_digest, new_digest, len(payload), first_manifest, now_iso()))

    written = volumes.put('primary', new_digest, payload)
    return new_digest, written


def _record_reception(db, manifest_id, ordinal, old_digest, new_digest, ok, error=None,
                      commit_failure=False):
    timestamp = now_iso()
    if ok:
        db.execute(
            'INSERT INTO legacy_receptions(manifest,ordinal,old_digest,new_digest,state,'
            'attempts,last_error,updated_at) VALUES(?,?,?,?,\'verified\',1,NULL,?) '
            'ON CONFLICT(manifest,ordinal) DO UPDATE SET new_digest=excluded.new_digest, '
            'state=\'verified\', attempts=attempts+1, last_error=NULL, updated_at=excluded.updated_at',
            (manifest_id, ordinal, old_digest, new_digest, timestamp))
    else:
        db.execute(
            'INSERT INTO legacy_receptions(manifest,ordinal,old_digest,new_digest,state,'
            'attempts,last_error,updated_at) VALUES(?,?,?,NULL,\'corrupt\',1,?,?) '
            'ON CONFLICT(manifest,ordinal) DO UPDATE SET state=\'corrupt\', attempts=attempts+1, '
            'last_error=excluded.last_error, updated_at=excluded.updated_at',
            (manifest_id, ordinal, old_digest, error, timestamp))
        if commit_failure:
            # 失败请求随后会让事务回滚；先把“损坏尝试”这一审计事实独立落盘。
            db.commit()


def receive_ordinal(db, volumes, manifest_id, ordinal, payload):
    """按清单序号投递原始块；序号绑定签收时的旧 SHA-512 摘要与长度。"""
    row = _manifest_row(db, manifest_id)
    if row['status'] == 'aborted':
        raise Conflict('旧清单已中止，不能再接收块')
    if isinstance(ordinal, bool) or not isinstance(ordinal, int):
        raise VaultError('块序号必须是整数')
    entries = _entries(db, manifest_id)
    if not 0 <= ordinal < len(entries):
        raise VaultError('块序号超出旧清单范围')
    entry = entries[ordinal]
    prior = db.execute('SELECT state,new_digest FROM legacy_receptions '
                       'WHERE manifest=? AND ordinal=?', (manifest_id, ordinal)).fetchone()
    try:
        new_digest, written = _bind_verified_bytes(
            db, volumes, entry['old_digest'], entry['size'], payload, first_manifest=manifest_id)
    except Conflict as exc:
        _record_reception(db, manifest_id, ordinal, entry['old_digest'], None, False,
                          error=str(exc), commit_failure=True)
        raise
    _record_reception(db, manifest_id, ordinal, entry['old_digest'], new_digest, True)
    return {
        'manifest_id': manifest_id,
        'ordinal': ordinal,
        'old_digest': entry['old_digest'],
        'digest': new_digest,
        'sha256': new_digest,
        'size': entry['size'],
        'duplicate': bool(prior is not None and prior['state'] == 'verified'
                          and prior['new_digest'] == new_digest),
        'stored': written,
        'state': 'verified',
    }


def receive_by_old_digest(db, volumes, old_digest, size_hint, payload):
    """按旧 SHA-512 摘要收件；一次投递覆盖所有清单中引用该摘要的序号。"""
    old_digest = old_digest_value(old_digest)
    expected_size = as_int(size_hint, 'size') if size_hint is not None else None
    new_digest, written = _bind_verified_bytes(db, volumes, old_digest, expected_size, payload)

    covered = []
    references = db.execute('SELECT manifest,ordinal FROM legacy_manifest_entries '
                            'WHERE old_digest=? ORDER BY manifest,ordinal', (old_digest,)).fetchall()
    for reference in references:
        manifest = db.execute('SELECT status FROM legacy_manifests WHERE id=?',
                              (reference['manifest'],)).fetchone()
        if manifest is None or manifest['status'] == 'aborted':
            continue
        _record_reception(db, reference['manifest'], reference['ordinal'], old_digest,
                          new_digest, True)
        covered.append({'manifest_id': reference['manifest'], 'ordinal': reference['ordinal']})
    return {
        'old_digest': old_digest,
        'digest': new_digest,
        'sha256': new_digest,
        'size': len(payload),
        'stored': written,
        'covered_references': covered,
        'state': 'verified',
    }


# ---------------------------------------------------------------- 发布凭据

def _order_leaves(order):
    return [[item['ordinal'], item['old_digest'], item['new_digest'], item['old_size']]
            for item in order]


def summarize(package, report=None):
    """把凭据与收件报告整理成可向值班员说明的发布结果。"""
    order = package.get('order', [])
    by_old = {}
    for item in order:
        by_old.setdefault(item['old_digest'], []).append(item['ordinal'])
    repeated = [
        {'old_digest': old_digest, 'ordinals': ordinals,
         'new_digest': next(item['new_digest'] for item in order if item['old_digest'] == old_digest)}
        for old_digest, ordinals in sorted(by_old.items(), key=lambda pair: pair[1][0])
        if len(ordinals) > 1
    ]
    reused = [{'old_digest': bucket['old_digest'], 'new_digest': bucket['new_digest'],
              'size': bucket['size'], 'ordinals': bucket['ordinals']}
             for bucket in (report or {}).get('reusable_blocks', [])]
    retransmitted = [{'old_digest': bucket['old_digest'], 'size': bucket['size'],
                      'ordinals': bucket['ordinals'], 'reason': bucket['reason']}
                     for bucket in (report or {}).get('retransmit_blocks', [])]
    return {
        'key': package.get('key'),
        'version': package.get('version'),
        'previous_version': package.get('previous_version'),
        'updated': package.get('updated'),
        'ordinal_count': package.get('ordinal_count'),
        'unique_blocks': package.get('unique_blocks'),
        'repeated_references': repeated,
        'reused_blocks': reused,
        'retransmitted_blocks': retransmitted,
        'credential_id': package.get('credential_id'),
        'credential_digest': package.get('credential_digest'),
    }


def publish_manifest(db, volumes, manifest_id):
    """核验齐备后发布整对象；重复发布返回同一份凭据（重试安全）。"""
    row = _manifest_row(db, manifest_id)

    if row['status'] == 'published':
        credential_row = db.execute('SELECT package FROM legacy_credentials WHERE manifest=?',
                                    (manifest_id,)).fetchone()
        package = json.loads(credential_row['package'])
        return {'manifest_id': manifest_id, 'key': row['key'], 'version': package['version'],
                'idempotent': True, 'created': False, 'credential': package,
                'summary': summarize(package)}

    if row['status'] == 'aborted':
        raise Conflict('旧清单已中止，不能发布')

    current_head = head(db, row['key'])
    if row['base_version'] is not None and row['base_version'] != current_head:
        raise Conflict('签收时的对象头基线已变化，请按当前键空间重新签收清单',
                       details={'key': row['key'], 'base_version': row['base_version'],
                                'current_version': current_head or None})

    entries = _entries(db, manifest_id)
    report = build_report(db, volumes, manifest_id, entries)
    if not report['complete']:
        raise Conflict('旧清单仍有块未通过双身份核验，不能发布；请按重传清单补传后重试',
                       details={'manifest_id': manifest_id, 'key': row['key'], 'report': report})

    order = []
    for entry in entries:
        identity = db.execute('SELECT new_digest FROM legacy_identities WHERE old_digest=?',
                              (entry['old_digest'],)).fetchone()
        order.append({'ordinal': entry['ordinal'], 'old_digest': entry['old_digest'],
                      'old_size': entry['size'], 'new_digest': identity['new_digest']})

    # 新仓版本按新 SHA-256 有序清单形成；重复旧引用保留为同摘要的多个序号行。
    version = write_version(db, row['key'],
                            [{'digest': item['new_digest'], 'size': item['old_size']} for item in order])
    version_signature = db.execute('SELECT signature FROM versions WHERE id=?',
                                   (version,)).fetchone()['signature']
    published_at = now_iso()
    unique_new = sorted({item['new_digest'] for item in order})
    package = {
        'format': CREDENTIAL_FORMAT,
        'kind': CREDENTIAL_KIND,
        'channel': 'lithvault/legacy-sha512',
        'credential_id': token(),
        'manifest_id': manifest_id,
        'client_ref': row['client_ref'],
        'key': row['key'],
        'old_algorithm': 'SHA-512',
        'new_algorithm': 'SHA-256',
        'manifest_fingerprint': row['fingerprint'],
        'signed_at': row['created_at'],
        'published_at': published_at,
        'version': version,
        'previous_version': current_head if current_head else None,
        'updated': current_head != 0,
        'object_bytes': row['total_bytes'],
        'ordinal_count': len(order),
        'unique_blocks': len(unique_new),
        'order': order,
        'version_signature': version_signature,
        'order_root': merkle_root(_order_leaves(order)),
        'block_root': merkle_root([[new_digest,
                                    next(item['old_size'] for item in order if item['new_digest'] == new_digest)]
                                   for new_digest in unique_new]),
    }
    package['credential_digest'] = credential_digest(package)

    db.execute(
        'INSERT INTO legacy_credentials(credential_id,manifest,version,key,package,digest,created_at) '
        'VALUES(?,?,?,?,?,?,?)',
        (package['credential_id'], manifest_id, version, row['key'],
         json.dumps(package, ensure_ascii=False), package['credential_digest'], published_at))
    db.execute("UPDATE legacy_manifests SET status='published', published_at=? WHERE id=?",
               (published_at, manifest_id))

    return {'manifest_id': manifest_id, 'key': row['key'], 'version': version,
            'previous_version': package['previous_version'], 'updated': package['updated'],
            'idempotent': False, 'created': True, 'credential': package,
            'report': report, 'summary': summarize(package, report)}


def credential_for_manifest(db, manifest_id):
    _manifest_row(db, manifest_id)
    row = db.execute('SELECT package FROM legacy_credentials WHERE manifest=?',
                     (manifest_id,)).fetchone()
    if not row:
        raise Missing('该旧清单尚未发布，没有发布凭据')
    return json.loads(row['package'])


def get_credential(db, credential_id):
    row = db.execute('SELECT package FROM legacy_credentials WHERE credential_id=?',
                      (credential_id,)).fetchone()
    if not row:
        raise Missing('发布凭据不存在')
    return json.loads(row['package'])


# ---------------------------------------------------------------- 凭据复验

def inspect_package(package):
    """不依赖仓库的凭据自洽检查：摘要链、顺序、版本签名与默克尔根。"""
    problems = []
    if not isinstance(package, dict):
        raise VaultError('发布凭据必须是 JSON 对象')
    if package.get('format') != CREDENTIAL_FORMAT or package.get('kind') != CREDENTIAL_KIND:
        raise VaultError('不是本兼容通道签发的发布凭据，或凭据格式不受支持')

    checks = {'credential_digest': False, 'order_shape': False, 'version_signature': False,
              'order_root': False, 'block_root': False, 'counts': False, 'identity_fields': False}

    claimed_digest = package.get('credential_digest')
    if isinstance(claimed_digest, str) and NEW_DIGEST_RE.fullmatch(claimed_digest.lower()):
        checks['credential_digest'] = credential_digest(package) == claimed_digest.lower()
    if not checks['credential_digest']:
        problems.append('凭据摘要重算不一致：凭据内容被改动或摘要字段无效')

    for field_name in ('credential_id', 'manifest_id', 'key', 'version', 'manifest_fingerprint'):
        if package.get(field_name) in (None, ''):
            problems.append(f'凭据缺少字段 {field_name}')
    checks['identity_fields'] = all(package.get(name) not in (None, '')
                                    for name in ('credential_id', 'manifest_id', 'key', 'version',
                                                 'manifest_fingerprint'))
    if isinstance(package.get('manifest_fingerprint'), str) and \
            not NEW_DIGEST_RE.fullmatch(package['manifest_fingerprint'].lower()):
        problems.append('manifest_fingerprint 不是有效 SHA-256')
        checks['identity_fields'] = False

    order = package.get('order')
    signature_rows = []
    if isinstance(order, list):
        shape_ok = True
        ordinals = []
        for index, item in enumerate(order):
            if not isinstance(item, dict):
                shape_ok = False
                problems.append(f'order[{index}] 不是对象')
                continue
            try:
                old_digest = old_digest_value(item.get('old_digest'))
                new_digest = new_digest_value(item.get('new_digest'))
                size = as_positive_int(item.get('old_size'), '块长度')
                ordinal = as_int(item.get('ordinal'), '序号')
            except VaultError as exc:
                shape_ok = False
                problems.append(f'order[{index}] 身份字段无效：{exc}')
                continue
            if ordinal != index:
                shape_ok = False
                problems.append(f'order[{index}] 的序号为 {ordinal}，与签收顺序位置不符')
            ordinals.append(ordinal)
            signature_rows.append([new_digest, size])
        checks['order_shape'] = shape_ok and ordinals == list(range(len(order)))
        if not checks['order_shape']:
            problems.append('凭据块顺序结构无效或序号不连续')

        if package.get('ordinal_count') == len(order):
            checks['counts'] = package.get('unique_blocks') == len({row[0] for row in signature_rows})
        else:
            problems.append('ordinal_count 与 order 长度不一致')
        if not checks['counts']:
            problems.append('凭据计数（ordinal_count/unique_blocks）与顺序不符')

        # 空顺序的规范指纹是 fingerprint([])，同样必须参与比较。
        if fingerprint(signature_rows) == package.get('version_signature'):
            checks['version_signature'] = True
        else:
            problems.append('按凭据顺序重算的版本签名与 version_signature 不符')

        if merkle_root(_order_leaves(order)) == package.get('order_root'):
            checks['order_root'] = True
        else:
            problems.append('order_root 重算不符：有序块映射被改动')

        unique_blocks = sorted({(row[0], row[1]) for row in signature_rows})
        if merkle_root([[new_digest, size] for new_digest, size in unique_blocks]) \
                == package.get('block_root'):
            checks['block_root'] = True
        else:
            problems.append('block_root 重算不符：唯一块集合被改动')
    else:
        problems.append('凭据缺少有序块清单 order')

    return {'checks': checks, 'problems': problems}


def verify_credential(db, volumes, package, check_physical=True):
    """完整复验：自洽链 + 本仓目录记录 + 盘上字节（含重算 SHA-512 绑定）。

    无仓库句柄时退化为凭据自洽复验（供离线 CLI 使用）。始终返回报告，
    ``valid=False`` 表示发现篡改或不一致；仅当凭据根本无法解析时抛 VaultError。
    """
    structural = inspect_package(package)
    checks = dict(structural['checks'])
    problems = list(structural['problems'])
    scope = 'self'

    if db is not None:
        scope = 'repository'
        credential_id = package.get('credential_id')
        credential_row = None
        if credential_id:
            credential_row = db.execute(
                'SELECT * FROM legacy_credentials WHERE credential_id=?',
                (credential_id,)).fetchone()
        checks['registered'] = credential_row is not None
        if credential_row is None:
            problems.append('该凭据未在当前归档仓的凭据表中登记')
        else:
            if credential_row['digest'] != package.get('credential_digest'):
                problems.append('仓内登记的凭据摘要与提交凭据不一致')
            stored_package = json.loads(credential_row['package'])
            if credential_digest(stored_package) != credential_row['digest']:
                problems.append('仓内保存的凭据自身摘要链异常')

        manifest_id = package.get('manifest_id')
        manifest_row = db.execute('SELECT * FROM legacy_manifests WHERE id=?',
                                  (manifest_id,)).fetchone() if manifest_id else None
        checks['manifest_registered'] = manifest_row is not None
        if manifest_row is None:
            problems.append('凭据引用的旧清单在本仓不存在')
        else:
            entries = _entries(db, manifest_id)
            recomputed_fp = manifest_fingerprint(manifest_row['key'], manifest_row['algorithm'], entries)
            checks['manifest_fingerprint'] = (
                recomputed_fp == manifest_row['fingerprint'] == package.get('manifest_fingerprint'))
            if not checks['manifest_fingerprint']:
                problems.append('旧清单签收顺序指纹与凭据中的 manifest_fingerprint 不符')
            if manifest_row['status'] != 'published':
                problems.append(f'旧清单当前状态为 {manifest_row["status"]}，并非已发布')

            version_row = db.execute('SELECT * FROM versions WHERE id=? AND key=?',
                                     (package.get('version'), package.get('key'))).fetchone()
            checks['version_registered'] = version_row is not None
            if version_row is None:
                problems.append('凭据指向的发布版本在本仓不存在')
            else:
                checks['version_signature'] = version_row['signature'] == package.get('version_signature')
                if not checks['version_signature']:
                    problems.append('版本表签名与凭据 version_signature 不符')
                version_blocks = records(db.execute(
                    'SELECT digest FROM version_blocks WHERE version=? ORDER BY ordinal',
                    (version_row['id'],)))
                expected_new = [item.get('new_digest') for item in package.get('order', [])]
                checks['version_order'] = [row['digest'] for row in version_blocks] == expected_new
                if not checks['version_order']:
                    problems.append('版本表实际块顺序与凭据记录的签收顺序不符')

        bindings_ok = True
        blocks_ok = True
        physical_ok = True
        sha512_ok = True
        unique_new = {}
        for item in package.get('order', []):
            old_digest = item.get('old_digest')
            new_digest = item.get('new_digest')
            identity = db.execute('SELECT new_digest,size FROM legacy_identities WHERE old_digest=?',
                                  (old_digest,)).fetchone()
            if identity is None or identity['new_digest'] != new_digest \
                    or identity['size'] != item.get('old_size'):
                bindings_ok = False
                problems.append(f'双身份绑定缺失或不一致：旧摘要 {str(old_digest)[:12]}…')
            block = db.execute('SELECT size FROM blocks WHERE digest=?', (new_digest,)).fetchone()
            if block is None or block['size'] != item.get('old_size'):
                blocks_ok = False
                problems.append(f'新仓块登记缺失或长度不符：{str(new_digest)[:12]}…')
            unique_new[new_digest] = item

        checks['identity_bindings'] = bindings_ok
        checks['block_registration'] = blocks_ok

        if check_physical and volumes is not None:
            for new_digest, item in unique_new.items():
                probe = volumes.probe('primary', new_digest)
                if probe.state != 'valid':
                    physical_ok = False
                    problems.append(f'主盘块不可信（{probe.state}）：{str(new_digest)[:12]}…')
                    continue
                if sha512_hex(probe.data) != item.get('old_digest'):
                    sha512_ok = False
                    problems.append(f'盘上字节重算 SHA-512 与旧身份不符：{str(new_digest)[:12]}…')
        checks['physical_bytes'] = physical_ok
        checks['sha512_binding_on_disk'] = sha512_ok

    return {
        'valid': not problems,
        'scope': scope,
        'credential_id': package.get('credential_id'),
        'manifest_id': package.get('manifest_id'),
        'key': package.get('key'),
        'version': package.get('version'),
        'checks': checks,
        'problems': problems,
    }


# ---------------------------------------------------------------- 离线 CLI

def _load_json_file(path):
    try:
        with open(path, encoding='utf-8') as stream:
            return json.load(stream)
    except OSError as exc:
        raise VaultError(f'凭据文件无法读取：{exc}') from exc
    except ValueError as exc:
        raise VaultError('凭据文件不是有效 JSON') from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description='旧归档兼容通道：凭据复验与清单状态')
    subparsers = parser.add_subparsers(dest='command', required=True)

    verify_parser = subparsers.add_parser('verify', help='复验发布凭据（无 --data 时仅做自洽复验）')
    verify_parser.add_argument('credential', help='发布凭据 JSON 文件')
    verify_parser.add_argument('--data', default=os.environ.get('LITHVAULT_DATA'),
                               help='归档仓根目录；提供后对照目录与盘上字节完整复验')

    status_parser = subparsers.add_parser('status', help='查看旧清单签收与收件状态')
    status_parser.add_argument('manifest_id')
    status_parser.add_argument('--data', default=os.environ.get('LITHVAULT_DATA', '.lithvault'))

    options = parser.parse_args(argv)
    try:
        if options.command == 'verify':
            package = _load_json_file(options.credential)
            if options.data:
                from .config import Layout
                from .store import Store
                store = Store(Layout.at(options.data))
                report = store.call(verify_credential, package, physical=True)
            else:
                report = verify_credential(None, None, package)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            if not report['valid']:
                parser.exit(1, '凭据复验未通过：' + '；'.join(report['problems']) + '\n')
            return
        from .config import Layout
        from .store import Store
        store = Store(Layout.at(options.data))
        view = store.call(manifest_detail, options.manifest_id, physical=True)
        print(json.dumps(view, ensure_ascii=False, indent=2))
    except VaultError as exc:
        parser.exit(1, f'操作失败：{exc}\n')


if __name__ == '__main__':
    main()
