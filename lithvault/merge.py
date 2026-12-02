"""三方合成：以共同基础检查点和左右两份后续检查点冻结出新的恢复点。

合成点只引用已有版本，不复制对象字节，也不创建新版本；因此大对象无需额外落盘。
预览记录每个键的基础/左侧/右侧版本、内容摘要和分块数量，确认时必须先解决全部冲突，
并在同一元数据事务中重算源检查点清单、状态和退役申请。源检查点之后退役或被回收时，
合成点通过自己的成员引用继续独立可读。
"""
import json

from .catalog import records
from .checkpoints import active
from .errors import Conflict, Missing, VaultError
from .identity import digest, fingerprint, label, token
from .reads import read_version

CATEGORIES = ('unchanged', 'left_change', 'right_change', 'added_left', 'added_right',
              'converged', 'equivalent', 'deleted', 'conflict')


def _text(value, field, limit=240):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
        raise VaultError(f'{field}需要 1 至 {limit} 个可显示字符')
    return value.strip()


def _checkpoint(db, selected):
    row = db.execute('SELECT * FROM checkpoints WHERE id=?', (selected,)).fetchone()
    if not row:
        raise Missing('检查点不存在')
    return dict(row)


def _manifest(db, selected):
    rows = records(db.execute(
        'SELECT i.key, v.id AS version, v.bytes, v.signature, v.content, v.deleted, '
        '(SELECT count(*) FROM version_blocks b WHERE b.version=v.id) AS chunks '
        'FROM checkpoint_items i JOIN versions v ON v.id=i.version WHERE i.checkpoint=? ORDER BY i.key',
        (selected,)))
    return {row['key']: row for row in rows}


def _retire_requests(db, selected):
    return records(db.execute('SELECT initiator,reason,requested_at FROM retirement_requests '
                              'WHERE checkpoint=? ORDER BY initiator', (selected,)))


def _fill_content(db, volumes, rows):
    """补算缺少内容摘要的版本；只在预览时发生，并写回元数据作为后续依据。

    分块方式可能不同而字节完全相同，所以内容摘要必须读取实际字节，不能只看版本签名。
    """
    filled = {}
    for row in rows:
        version = row['version']
        if row['content']:
            filled[version] = row['content']
            continue
        if version not in filled:
            entry, data = read_version(db, volumes, row['key'], version)
            value = digest(data)
            db.execute('UPDATE versions SET content=? WHERE id=?', (value, entry['id']))
            filled[version] = value
        row['content'] = filled[version]
    return rows


def _entry(row):
    if row is None:
        return {'state': 'absent'}
    return {'state': 'present', 'version': row['version'], 'bytes': row['bytes'],
            'signature': row['signature'], 'content': row['content'], 'chunks': row['chunks']}


def _pick_later(left, right):
    return ('left', left) if left['version'] >= right['version'] else ('right', right)


def _compose(base, left, right):
    """返回 (分类, 冲突类别, 选择侧, 选择版本, 依据)。"""
    if base is None and left is None and right is None:
        return 'deleted', None, None, None, '三个检查点都没有该键'
    if base is None:
        if left is None:
            return 'added_right', None, 'right', right['version'], f'基础无此键，仅右侧新增 v{right["version"]}'
        if right is None:
            return 'added_left', None, 'left', left['version'], f'基础无此键，仅左侧新增 v{left["version"]}'
        if left['version'] == right['version']:
            return ('converged', None, 'left', left['version'],
                    f'基础无此键，两侧同时新增同一版本 v{left["version"]}')
        if left['content'] == right['content']:
            side, row = _pick_later(left, right)
            return ('equivalent', None, side, row['version'],
                    f'基础无此键，两侧新增内容摘要相同但版本/分块不同，采用较新代际 v{row["version"]}')
        return 'conflict', 'content', None, None, '基础无此键，两侧各自新增了不同内容'
    if left is None and right is None:
        return 'deleted', None, None, None, '两侧都删除该键，合成清单不保留'
    if left is None:
        if right['version'] == base['version']:
            return 'deleted', None, None, None, '左侧删除且右侧与基础相同，合成清单不保留该键'
        return ('conflict', 'delete_modify', None, None,
                f'左侧删除 v{base["version"]}，右侧改为 v{right["version"]}，需要人工决定保留还是删除')
    if right is None:
        if left['version'] == base['version']:
            return 'deleted', None, None, None, '右侧删除且左侧与基础相同，合成清单不保留该键'
        return ('conflict', 'delete_modify', None, None,
                f'右侧删除 v{base["version"]}，左侧改为 v{left["version"]}，需要人工决定保留还是删除')
    # 以下分支确认三个检查点都含有该键。
    if left['version'] == base['version'] and right['version'] == base['version']:
        return ('unchanged', None, 'base', base['version'], f'两侧与共同基础相同，沿用 v{base["version"]}')
    if left['version'] == base['version']:
        if right['content'] == base['content']:
            return ('equivalent', None, 'right', right['version'],
                    f'仅右侧变化，内容摘要与基础相同，分块方式或版本号不同，采用右侧 v{right["version"]}')
        return ('right_change', None, 'right', right['version'],
                f'仅右侧相对基础变化，采用右侧 v{right["version"]}')
    if right['version'] == base['version']:
        if left['content'] == base['content']:
            return ('equivalent', None, 'left', left['version'],
                    f'仅左侧变化，内容摘要与基础相同，分块方式或版本号不同，采用左侧 v{left["version"]}')
        return ('left_change', None, 'left', left['version'],
                f'仅左侧相对基础变化，采用左侧 v{left["version"]}')
    if left['version'] == right['version']:
        return ('converged', None, 'left', left['version'],
                f'两侧都改为同一新版本 v{left["version"]}')
    if left['content'] == right['content']:
        side, row = _pick_later(left, right)
        return ('equivalent', None, side, row['version'],
                f'两侧内容摘要相同但版本/分块不同，采用较新代际 v{row["version"]}')
    return ('conflict', 'content', None, None,
            f'两侧都相对基础修改且内容摘要不同（左 v{left["version"]}，右 v{right["version"]}），需要人工选择')


def _snapshot(db, selected_ids):
    """记录三个源检查点的清单、状态、退役申请及被引用版本的块清单，作为确认的前置条件。"""
    sources = []
    versions = {}
    for selected in selected_ids:
        row = _checkpoint(db, selected)
        manifest = _manifest(db, selected)
        for key, item in manifest.items():
            versions[str(item['version'])] = {
                'key': key, 'bytes': item['bytes'], 'signature': item['signature'],
                'content': item['content'],
                'blocks': [block[0] for block in db.execute(
                    'SELECT digest FROM version_blocks WHERE version=? ORDER BY ordinal', (item['version'],))],
            }
        sources.append({'id': row['id'], 'name': row['name'], 'status': row['status'],
                        'items': {key: item['version'] for key, item in manifest.items()},
                        'retire_requests': _retire_requests(db, selected)})
    return {'sources': sources, 'versions': dict(sorted(versions.items()))}


def _apply_resolution(db, preview, key, side, reason):
    item = db.execute('SELECT * FROM merge_items WHERE preview=? AND key=?', (preview['id'], key)).fetchone()
    if not item:
        raise Missing('预览中没有这个键')
    if item['category'] != 'conflict':
        raise Conflict('该键不是未决冲突，不需要人工选择')
    if side not in ('left', 'right'):
        raise VaultError('人工选择必须是 left 或 right')
    entry = json.loads(item['details'])[side]
    if entry['state'] == 'absent' and item['conflict_kind'] == 'content':
        raise Conflict('两侧都有内容冲突时必须保留一个存在的版本')
    reason = _text(reason, '选择依据')
    db.execute('UPDATE merge_items SET resolution=?,chosen_side=?,chosen_version=?,reason=? '
               'WHERE preview=? AND key=?',
               (side, side, entry.get('version'), reason, preview['id'], key))


def preview(db, volumes, base, left, right, name, created_by='值班员'):
    if type(base) is not int or type(left) is not int or type(right) is not int:
        raise VaultError('三个检查点编号必须是整数')
    if len({base, left, right}) != 3:
        raise Conflict('共同基础与左右两侧必须是三个不同检查点')
    name = label(name)
    created_by = label(created_by)
    for source in (base, left, right):
        active(db, source)
    manifests = {source: _manifest(db, source) for source in (base, left, right)}
    rows = [row for manifest in manifests.values() for row in manifest.values()]
    rows = _fill_content(db, volumes, rows)
    # 补算后重新读取清单，保证合成依据与写入预览的 content 一致。
    manifests = {source: _manifest(db, source) for source in (base, left, right)}
    snapshot = _snapshot(db, (base, left, right))
    basis = fingerprint(snapshot)
    preview_id = token()
    db.execute('INSERT INTO merge_previews(id,name,base,left,right,basis,sources,status,created_by) '
               'VALUES(?,?,?,?,?,?,?,?,?)',
               (preview_id, name, base, left, right, basis,
                json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(',', ':')), 'open', created_by))
    for key in sorted(set(manifests[base]) | set(manifests[left]) | set(manifests[right])):
        row_base, row_left, row_right = (manifests[source].get(key) for source in (base, left, right))
        category, conflict_kind, chosen_side, chosen_version, reason = _compose(row_base, row_left, row_right)
        details = {'base': _entry(row_base), 'left': _entry(row_left), 'right': _entry(row_right)}
        db.execute('INSERT INTO merge_items(preview,key,category,conflict_kind,details,resolution,'
                   'chosen_side,chosen_version,reason) VALUES(?,?,?,?,?,?,?,?,?)',
                   (preview_id, key, category, conflict_kind,
                    json.dumps(details, ensure_ascii=False, sort_keys=True), None,
                    chosen_side, chosen_version, reason))
    return detail(db, preview_id)


def _row(db, selected):
    row = db.execute('SELECT * FROM merge_previews WHERE id=?', (selected,)).fetchone()
    if not row:
        raise Missing('合成预览不存在')
    return dict(row)


def _public_item(item):
    details = json.loads(item['details'])
    return {'key': item['key'], 'category': item['category'], 'conflict_kind': item['conflict_kind'],
            'conflict': item['category'] == 'conflict', 'resolution': item['resolution'],
            'chosen_side': item['chosen_side'], 'chosen_version': item['chosen_version'],
            'reason': item['reason'], 'base': details['base'], 'left': details['left'],
            'right': details['right']}


def detail(db, selected):
    row = _row(db, selected)
    source_rows = {source: _checkpoint(db, source) for source in (row['base'], row['left'], row['right'])}
    items = [_public_item(item) for item in records(db.execute(
        'SELECT * FROM merge_items WHERE preview=? ORDER BY key', (selected,)))]
    conflicts = sum(item['conflict'] for item in items)
    unresolved = sum(item['conflict'] and item['resolution'] is None for item in items)
    stale = row['status'] == 'open' and fingerprint(_snapshot(db, (row['base'], row['left'], row['right']))) != row['basis']
    return {'id': row['id'], 'name': row['name'], 'status': row['status'], 'basis': row['basis'],
            'stale': stale, 'created_by': row['created_by'], 'created_at': row['created_at'],
            'confirmed_by': row['confirmed_by'], 'applied_at': row['applied_at'], 'origin': row['origin'],
            'base': {key: source_rows[row['base']][key] for key in ('id', 'name', 'status')},
            'left': {key: source_rows[row['left']][key] for key in ('id', 'name', 'status')},
            'right': {key: source_rows[row['right']][key] for key in ('id', 'name', 'status')},
            'conflicts': conflicts, 'unresolved': unresolved,
            'complete': row['status'] == 'open' and not stale and unresolved == 0,
            'items': items}


def listing(db):
    rows = records(db.execute(
        "SELECT p.*, (SELECT count(*) FROM merge_items i WHERE i.preview=p.id AND i.category='conflict') "
        "AS conflicts, (SELECT count(*) FROM merge_items i WHERE i.preview=p.id AND i.category='conflict' "
        "AND i.resolution IS NULL) AS unresolved FROM merge_previews p ORDER BY p.created_at DESC, p.id"))
    result = []
    for row in rows:
        result.append({'id': row['id'], 'name': row['name'], 'status': row['status'],
                       'created_by': row['created_by'], 'created_at': row['created_at'],
                       'origin': row['origin'], 'conflicts': row['conflicts'], 'unresolved': row['unresolved'],
                       'stale': row['status'] == 'open' and fingerprint(
                           _snapshot(db, (row['base'], row['left'], row['right']))) != row['basis'],
                       'base': row['base'], 'left': row['left'], 'right': row['right']})
    return result


def report(db, selected):
    row = _row(db, selected)
    payload = detail(db, selected)
    payload['format'] = 1
    payload['sources'] = json.loads(row['sources'])
    payload['generated_at'] = row['created_at']
    return payload


def resolve(db, selected, key, side, reason):
    row = _row(db, selected)
    if row['status'] == 'applied':
        raise Conflict('合成已确认，不能修改人工选择')
    if row['status'] != 'open':
        raise Conflict('合成预览已失效，请重新预览')
    _apply_resolution(db, row, key, side, reason)
    return detail(db, selected)


def confirm(db, volumes, selected, confirmed_by, resolutions=None):
    row = _row(db, selected)
    if row['status'] == 'applied':
        checkpoint = _checkpoint(db, row['origin'])
        return {'id': row['id'], 'state': 'applied', 'checkpoint': checkpoint,
                'objects': len(records(db.execute('SELECT key FROM checkpoint_items WHERE checkpoint=?',
                                                  (row['origin'],)))), 'versions_created': 0}
    if row['status'] != 'open':
        raise Conflict('合成预览已失效，请重新预览')
    confirmed_by = label(confirmed_by)
    if resolutions is not None:
        if not isinstance(resolutions, list):
            raise VaultError('人工选择需要数组')
        for choice in resolutions:
            if not isinstance(choice, dict):
                raise VaultError('人工选择格式无效')
            _apply_resolution(db, row, choice.get('key'), choice.get('side'), choice.get('reason'))
    current = _snapshot(db, (row['base'], row['left'], row['right']))
    if fingerprint(current) != row['basis']:
        raise Conflict('前置条件已失效：源检查点清单、状态或退役申请与预览时不同，请重新预览后再确认')
    items = records(db.execute('SELECT * FROM merge_items WHERE preview=? ORDER BY key', (selected,)))
    unresolved = [item for item in items if item['category'] == 'conflict' and item['resolution'] is None]
    if unresolved:
        raise Conflict(f'仍有 {len(unresolved)} 个未决冲突，不能交付成完整合成点')
    chosen = [(item['key'], item['chosen_version']) for item in items
              if item['category'] != 'deleted' and item['chosen_version'] is not None]
    digests = set()
    for key, version in chosen:
        version_row = db.execute('SELECT * FROM versions WHERE id=? AND key=?', (version, key)).fetchone()
        if not version_row or version_row['deleted']:
            raise Conflict('合成结果引用的版本已不可用，请重新预览')
        for block in db.execute('SELECT digest FROM version_blocks WHERE version=? ORDER BY ordinal', (version,)):
            digests.add(block['digest'])
    for digest in sorted(digests):
        if not any(volumes.probe(role, digest).state == 'valid' for role in volumes.roots):
            raise Conflict(f'合成结果中的块 {digest[:12]} 已没有有效副本，请修复后重新预览')
    if db.execute('SELECT 1 FROM checkpoints WHERE name=?', (row['name'],)).fetchone():
        raise Conflict('检查点名称已存在，请重新预览并更换名称')
    created = db.execute("INSERT INTO checkpoints(name,status) VALUES(?,'active')", (row['name'],)).lastrowid
    db.executemany('INSERT INTO checkpoint_items VALUES(?,?,?)', [(created, key, version) for key, version in chosen])
    db.execute("UPDATE merge_previews SET status='applied',origin=?,confirmed_by=?,applied_at=CURRENT_TIMESTAMP "
               'WHERE id=?', (created, confirmed_by, selected))
    return {'id': row['id'], 'state': 'applied', 'name': row['name'],
            'checkpoint': {'id': created, 'name': row['name'], 'status': 'active'},
            'objects': len(chosen), 'deleted': len(items) - len(chosen),
            'referenced_versions': sorted(version for _, version in chosen),
            'versions_created': 0, 'confirmed_by': confirmed_by, 'basis': row['basis']}
