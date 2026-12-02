"""上传会话：分块暂存、续传清单、提交回执与会话代际约束。

续传约定：
- 建会话时浏览器可提交与分块一一对应的摘要清单 ``chunks``（每项为 SHA-256
  十六进制，或 ``{'digest': ..., 'size': ...}``）。清单绑定具体文件内容，
  之后任何序号收到的字节摘要都必须与清单一致，选错文件的块在写盘前即被拒绝。
- ``GET /api/uploads/{id}`` 返回每个序号的验真状态、缺失序号、已收字节与
  当前对象头，页面重开后据此只补未验真的块。
- 对象头在会话开放期间被同事发布换代后，旧会话发布返回 409；可基于新头
  另开会话并通过 ``inherit`` 复制与新清单一致的已验真块进度。
"""
import json
import time

from .catalog import records
from .config import BLOCK_LIMIT, OBJECT_LIMIT, PART_LIMIT
from .errors import Conflict, Missing, VaultError
from .identity import block_id, digest, key_name, token
from .versioning import head, write_version


def get(db, session):
    row = db.execute('SELECT * FROM uploads WHERE id=?', (session,)).fetchone()
    if not row:
        raise Missing('上传会话不存在')
    return dict(row)


def _normalize_manifest(chunks, count):
    """把客户端清单归一为 JSON 文本；未提供清单时返回 None（兼容旧入口）。"""
    if chunks is None:
        return None
    if not isinstance(chunks, list) or len(chunks) != count:
        raise VaultError('块清单数量与块数不一致')
    normalized = []
    for item in chunks:
        if isinstance(item, str):
            expected = block_id(item)
            size = None
        elif isinstance(item, dict):
            expected = block_id(item.get('digest'))
            size = item.get('size')
            if size is not None and (isinstance(size, bool) or type(size) is not int
                                     or not 0 <= size <= BLOCK_LIMIT):
                raise VaultError('清单中的块大小超出范围')
        else:
            raise VaultError('块清单格式无效')
        normalized.append([expected, size])
    return json.dumps(normalized, separators=(',', ':'))


def _parse_manifest(value):
    if not value:
        return []
    try:
        raw = json.loads(value)
    except (ValueError, TypeError) as exc:
        raise VaultError('会话块清单已损坏') from exc
    if not isinstance(raw, list):
        raise VaultError('会话块清单已损坏')
    return [{'ordinal': index, 'digest': item[0], 'size': item[1] if len(item) > 1 else None}
            for index, item in enumerate(raw)]


def _file_name(value):
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 240:
        raise VaultError('文件名长度无效')
    return value.strip()[:240]


def open_session(db, key, count, *, size=None, chunks=None, file_name=None, inherit=None):
    key = key_name(key)
    if type(count) is not int or isinstance(count, bool) or not 0 <= count <= PART_LIMIT:
        raise VaultError('块数量超出范围')
    if size is not None and (isinstance(size, bool) or type(size) is not int
                             or not 0 <= size <= OBJECT_LIMIT):
        raise VaultError('文件大小超出 8 MiB 范围')
    manifest = _normalize_manifest(chunks, count)
    name = _file_name(file_name)
    now = int(time.time())

    inherited = []
    if inherit is not None:
        old = get(db, inherit)
        if old['key'] != key:
            raise Conflict('继承进度只能用于同一对象键的会话')
        if old['status'] != 'open':
            raise Conflict('只能从开放中的会话继承已验真块')
        # 重开的会话必须锚定当前对象头，旧基线不再带入新会话。
        base = head(db, key)
        session = token()
        db.execute('INSERT INTO uploads(id,key,base,count,status,result,size,file_name,manifest,created_at)'
                   ' VALUES(?,?,?,?,?,NULL,?,?,?,?)',
                   (session, key, base, count, 'open', size, name, manifest, now))
        expected = {entry['ordinal']: entry['digest'] for entry in _parse_manifest(manifest)}
        old_parts = records(db.execute(
            'SELECT ordinal,digest FROM upload_parts WHERE upload=? ORDER BY ordinal', (inherit,)))
        for part in old_parts:
            ordinal = part['ordinal']
            if ordinal >= count or (expected and expected.get(ordinal) != part['digest']):
                continue
            db.execute('INSERT OR IGNORE INTO upload_parts VALUES(?,?,?)',
                       (session, ordinal, part['digest']))
            inherited.append(ordinal)
    else:
        session = token()
        base = head(db, key)
        db.execute('INSERT INTO uploads(id,key,base,count,status,result,size,file_name,manifest,created_at)'
                   ' VALUES(?,?,?,?,?,NULL,?,?,?,?)',
                   (session, key, base, count, 'open', size, name, manifest, now))
    return describe(db, get(db, session), inherited=inherited)


def stage(db, volumes, session, ordinal, payload):
    row = get(db, session)
    if row['status'] != 'open':
        raise Conflict('上传会话已关闭')
    if type(ordinal) is not int or not 0 <= ordinal < row['count'] or not 0 < len(payload) <= BLOCK_LIMIT:
        raise VaultError('块序号或大小超出会话范围')
    key = digest(payload)
    manifest = _parse_manifest(row['manifest'])
    if manifest:
        expected = manifest[ordinal]['digest'] if ordinal < len(manifest) else None
        if expected is not None and expected != key:
            # 先于任何物理写入拒绝：选错文件的块既不落盘也不进入会话进度。
            raise Conflict(f'第 {ordinal + 1} 块内容与会话文件清单的摘要不一致，'
                           '已拒绝写入；原会话已验真进度保持不变')
    prior = db.execute('SELECT digest FROM upload_parts WHERE upload=? AND ordinal=?',
                       (session, ordinal)).fetchone()
    if prior and prior['digest'] != key:
        raise Conflict('该位置已收到不同的内容')
    volumes.put('primary', key, payload)
    db.execute('INSERT OR IGNORE INTO blocks VALUES(?,?)', (key, len(payload)))
    db.execute('INSERT OR IGNORE INTO upload_parts VALUES(?,?,?)', (session, ordinal, key))
    return {'ordinal': ordinal, 'digest': key, 'bytes': len(payload),
            'duplicate': prior is not None}


def parts(db, session):
    return records(db.execute('SELECT p.ordinal,b.digest,b.size FROM upload_parts p JOIN blocks b USING(digest) '
                              'WHERE p.upload=? ORDER BY p.ordinal', (session,)))


def describe(db, row, *, inherited=None):
    """会话的续传视图：逐块状态、缺口字节与对象头代际。"""
    part_rows = parts(db, row['id'])
    have = {part['ordinal']: part for part in part_rows}
    manifest = _parse_manifest(row['manifest'])
    chunks = []
    for ordinal in range(row['count']):
        planned = manifest[ordinal] if ordinal < len(manifest) else None
        received = have.get(ordinal)
        chunks.append({
            'ordinal': ordinal,
            'digest': received['digest'] if received else (planned['digest'] if planned else None),
            'expected_digest': planned['digest'] if planned else None,
            'size': received['size'] if received else (planned['size'] if planned and planned['size'] is not None else None),
            'state': 'verified' if received else 'pending',
        })
    current = head(db, row['key'])
    received_bytes = sum(part['size'] for part in part_rows)
    return {
        'id': row['id'],
        'key': row['key'],
        'base': row['base'],
        'count': row['count'],
        'status': row['status'],
        'result': row['result'],
        'size': row['size'],
        'file_name': row['file_name'],
        'created_at': row['created_at'],
        'parts': part_rows,
        'chunks': chunks,
        'verified_ordinals': sorted(have),
        'missing_ordinals': [i for i in range(row['count']) if i not in have],
        'received_bytes': received_bytes,
        'total_bytes': row['size'],
        'head_current': current,
        'head_changed': row['base'] != current,
        'inherited_ordinals': sorted(inherited or []),
        'manifest': manifest,
    }


def inspect(db, session):
    return describe(db, get(db, session))


def list_sessions(db, status=None):
    if status is not None and status not in ('open', 'published', 'aborted'):
        raise VaultError('会话状态筛选无效')
    sql = 'SELECT * FROM uploads'
    params = ()
    if status:
        sql += ' WHERE status=?'
        params = (status,)
    sql += ' ORDER BY rowid DESC'
    return [describe(db, dict(row)) for row in db.execute(sql, params)]


def publish(db, volumes, session):
    row = get(db, session)
    if row['status'] == 'published':
        return {'version': row['result'], 'key': row['key']}
    current = head(db, row['key'])
    if row['status'] != 'open':
        raise Conflict('会话已关闭')
    if row['base'] != current:
        base_text = f'v{row["base"]}' if row['base'] else '空'
        raise Conflict(f'对象头已换代：会话基线为 {base_text}，当前为 v{current}；'
                       '旧会话不能发布，请基于最新对象头另开会话并继承已验真块')
    blocks = parts(db, session)
    if row['count'] != len(blocks) or sum(b['size'] for b in blocks) > OBJECT_LIMIT:
        raise Conflict('块尚未齐备或对象超过 8 MiB')
    if any(volumes.probe('primary', b['digest']).state != 'valid' for b in {b['digest']: b for b in blocks}.values()):
        raise Conflict('暂存块已不可用，请重传后再次提交')
    version = write_version(db, row['key'], blocks)
    close(db, session, 'published', version)
    return {'version': version, 'key': row['key']}


def close(db, session, status, result=None):
    db.execute('DELETE FROM upload_parts WHERE upload=?', (session,))
    db.execute('UPDATE uploads SET status=?,result=? WHERE id=?', (status, result, session))


def abort(db, session):
    if get(db, session)['status'] == 'published':
        raise Conflict('已发布的会话不能中止')
    close(db, session, 'aborted')
    return get(db, session)
