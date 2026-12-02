"""成组对象的同批发布。

一个发布组把多个已经分块接收的上传会话绑成一个投递批次（例如空间索引与
对应数据）。组内所有对象在同一个元数据事务中完成校验、版本写入和对象头
换代，因此读者要么同时看到整组新版本，要么看到提交前的状态：各会话仍为
开放状态、已接收的序号块原样保留，各原对象头（含被竞争换代的历史版本）
仍可按版本号读取。

组标识是重试的幂等边界：

* 组已 ``published`` 时再次提交，直接返回保存的首次回执（``replayed=true``），
  即使组内键后来又被其他发布换代也不会重新校验或重复生成版本；
* 组仍 ``open`` 时重试会重新校验。若某个成员会话打开时绑定的对象头已经
  被后来的单对象发布或另一个组占用，返回 409 与结构化问题清单，其中
  ``occupant`` 指明代际占用者（``group`` / ``upload`` / ``remove``），
  从而把“以前已完成的组”与“后来另组占用的键”区分开。
"""
import json
import re
import sqlite3

from .catalog import records
from .config import OBJECT_LIMIT
from .errors import Conflict, Missing, VaultError
from .identity import label, token
from .uploads import close as close_session
from .uploads import get as get_session
from .uploads import parts as session_parts
from .versioning import head, write_version

GROUP_ID_RE = re.compile(r'^[a-f0-9]{32}$')
GROUP_MEMBER_LIMIT = 64


def _group_row(db, group_id):
    row = db.execute('SELECT * FROM publish_groups WHERE id=?', (group_id,)).fetchone()
    if not row:
        raise Missing('发布组不存在')
    return dict(row)


def _member_rows(db, group_id):
    return records(db.execute(
        'SELECT m.ordinal, m.upload AS session, m.key, m.base '
        'FROM group_members m WHERE m.group_id=? ORDER BY m.ordinal', (group_id,)))


def _group_receipt_owner(db, key, version):
    """若某个已发布组的回执记录了该 (键, 版本)，返回 (组 id, 成员会话 id)。

    仅凭 group_members 关联会把“组成员会话被单对象流程独立发布”的版本
    误记为组发布；组回执是组事务实际写入版本的权威记录。
    """
    rows = db.execute(
        "SELECT id, receipt FROM publish_groups WHERE status='published' AND receipt IS NOT NULL").fetchall()
    for row in rows:
        try:
            receipt = json.loads(row['receipt'])
        except (ValueError, TypeError):
            continue
        for member in receipt.get('members', []):
            if member.get('key') == key and member.get('version') == version:
                return row['id'], member.get('session')
    return None


def occupant_of(db, key, version):
    """找出写入当前对象头版本的发布来源。

    组发布成功后回执逐成员记录其版本，因此可回溯到占用该键的另一个组；
    若该版本来自恰好是某组成员的会话的单对象发布（回执中没有该版本），
    则回溯到上传会话；删除标记来自 remove 流程，没有上传行。
    """
    owned = _group_receipt_owner(db, key, version)
    if owned:
        group_id, session = owned
        return {'kind': 'group', 'id': group_id, 'session': session, 'version': version}
    row = db.execute(
        "SELECT id AS upload FROM uploads WHERE key=? AND result=? AND status='published' "
        "ORDER BY rowid DESC LIMIT 1", (key, version)).fetchone()
    if row:
        return {'kind': 'upload', 'id': row['upload'], 'version': version}
    version_row = db.execute('SELECT deleted FROM versions WHERE id=? AND key=?',
                             (version, key)).fetchone()
    if version_row and version_row['deleted']:
        return {'kind': 'remove', 'version': version}
    return None


def detail(db, group_id):
    """返回组状态、回执和每个成员会话的实时接收/对象头情况。"""
    group = _group_row(db, group_id)
    receipt = json.loads(group['receipt']) if group['receipt'] else None
    members = []
    for member in _member_rows(db, group_id):
        session = get_session(db, member['session'])
        received = db.execute('SELECT count(*) AS n FROM upload_parts WHERE upload=?',
                              (member['session'],)).fetchone()['n']
        current = head(db, member['key'])
        current_row = db.execute('SELECT deleted FROM versions WHERE id=?',
                                 (current,)).fetchone() if current else None
        members.append({
            'ordinal': member['ordinal'],
            'session': member['session'],
            'key': member['key'],
            'base': member['base'],
            'count': session['count'],
            'received': received,
            'session_status': session['status'],
            'result': session['result'],
            'current_version': current,
            'current_deleted': bool(current_row and current_row['deleted']),
            'occupant': occupant_of(db, member['key'], current) if current else None,
        })
    return {'id': group['id'], 'name': group['name'], 'status': group['status'],
            'receipt': receipt, 'members': members}


def create_group(db, sessions, name=None, group_id=None):
    """把若干开放会话组成一个发布组。

    组只绑定会话与打开时的对象头基线，不移动任何对象头。会话至多属于
    一个组；已发布或已中止的会话不能入组。
    """
    if not isinstance(sessions, list) or not sessions or len(sessions) > GROUP_MEMBER_LIMIT:
        raise VaultError(f'发布组需要 1 至 {GROUP_MEMBER_LIMIT} 个会话')
    if any(not isinstance(sid, str) or not GROUP_ID_RE.fullmatch(sid) for sid in sessions):
        raise VaultError('会话标识必须是 32 位小写十六进制')
    if len(set(sessions)) != len(sessions):
        raise VaultError('发布组内不能重复包含同一会话')
    if group_id is not None and (not isinstance(group_id, str)
                                 or not GROUP_ID_RE.fullmatch(group_id)):
        raise VaultError('组标识必须是 32 位小写十六进制')
    group_id = group_id or token()
    group_name = label(name) if name is not None else None

    existing = db.execute('SELECT id FROM publish_groups WHERE id=?', (group_id,)).fetchone()
    if existing:
        previous = [m['session'] for m in _member_rows(db, group_id)]
        if previous != sessions:
            raise Conflict('该组标识已绑定其他会话集合', code='group_id_conflict')
        return detail(db, group_id)

    members = []
    for ordinal, sid in enumerate(sessions):
        session = get_session(db, sid)
        if session['status'] != 'open':
            raise Conflict('会话已发布或中止，不能加入发布组', code='session_not_open',
                            details={'session': sid, 'status': session['status']})
        linked = db.execute('SELECT group_id FROM group_members WHERE upload=?',
                            (sid,)).fetchone()
        if linked:
            raise Conflict('该会话已属于另一个发布组', code='session_already_grouped',
                            details={'session': sid, 'group': linked['group_id']})
        members.append((ordinal, sid, session['key'], session['base']))

    try:
        db.execute("INSERT INTO publish_groups(id,name,status,receipt) VALUES(?,?, 'open',NULL)",
                   (group_id, group_name))
        db.executemany(
            'INSERT INTO group_members(group_id,ordinal,upload,key,base) VALUES(?,?,?,?,?)',
            [(group_id, ordinal, sid, key, base) for ordinal, sid, key, base in members])
    except sqlite3.IntegrityError as exc:
        raise Conflict('发布组创建失败：成员已被占用') from exc
    return detail(db, group_id)


def publish_group(db, volumes, group_id):
    """原子发布整组。重复提交已完成组时回放首次回执。"""
    group = _group_row(db, group_id)
    if group['status'] == 'published':
        receipt = json.loads(group['receipt'])
        return {'id': group_id, 'status': 'published', 'replayed': True, **receipt}
    if group['status'] == 'aborted':
        raise Conflict('发布组已取消，请使用仍保留的会话重新组建发布组',
                       code='group_aborted')

    members = _member_rows(db, group_id)
    if not members:
        raise Conflict('发布组没有成员会话', code='group_empty')

    problems = []
    prepared = []
    probed = set()
    for member in members:
        sid = member['session']
        session = get_session(db, sid)
        blocks = session_parts(db, sid) if session['status'] == 'open' else []

        if session['status'] != 'open':
            problems.append({'code': 'session_closed', 'session': sid,
                             'key': member['key'], 'status': session['status'],
                             'version': session['result']})
        elif session['count'] != len(blocks) or sum(b['size'] for b in blocks) > OBJECT_LIMIT:
            problems.append({'code': 'parts_incomplete', 'session': sid,
                             'key': member['key'], 'expected': session['count'],
                             'received': len(blocks)})
        else:
            # 组内两个会话可能引用同一块：摘要去重后只探测一次物理副本。
            for block in blocks:
                digest = block['digest']
                if digest in probed:
                    continue
                probed.add(digest)
                probe = volumes.probe('primary', digest)
                if probe.state != 'valid':
                    problems.append({'code': 'block_unavailable', 'digest': digest,
                                     'state': probe.state, 'session': sid, 'key': member['key']})

        # 与单对象发布相同的基线约束：会话打开时看到的对象头必须仍是当前头。
        current = head(db, member['key'])
        if session['base'] != current:
            problems.append({'code': 'head_changed', 'session': sid,
                             'key': member['key'], 'base': session['base'],
                             'current': current,
                             'occupant': occupant_of(db, member['key'], current)})

        if session['status'] == 'open' and session['count'] == len(blocks) \
                and sum(b['size'] for b in blocks) <= OBJECT_LIMIT:
            prepared.append((member, blocks))

    if problems:
        occupied = [p for p in problems if p['code'] == 'head_changed']
        code = 'group_keys_occupied' if occupied else 'group_not_ready'
        raise Conflict(
            '发布组未通过校验，整组没有对读者生效；各会话已接收内容与原对象头均保持不变',
            code=code,
            details={'group': group_id, 'replayed': False, 'problems': problems})

    # 全部成员齐备且基线未变：在当前元数据事务内一次性写入全部版本并换代。
    receipt_members = []
    versions = {}
    for member, blocks in prepared:
        key = member['key']
        version = write_version(db, key, blocks)
        close_session(db, member['session'], 'published', version)
        receipt_members.append({'ordinal': member['ordinal'], 'session': member['session'],
                               'key': key, 'version': version})
        versions[key] = version

    receipt = {'members': receipt_members, 'versions': versions}
    db.execute('UPDATE publish_groups SET status=?, receipt=? WHERE id=?',
                ('published', json.dumps(receipt, ensure_ascii=False), group_id))
    return {'id': group_id, 'status': 'published', 'replayed': False, **receipt}


def cancel_group(db, group_id):
    """取消未发布的组：解除组绑定，但不动会话、序号块和任何对象头。

    取消后成员会话仍为 open，可继续走单对象发布或加入新组。
    """
    group = _group_row(db, group_id)
    if group['status'] != 'open':
        raise Conflict('只有未发布的发布组可以取消', code='group_not_open',
                      details={'status': group['status']})
    released = [m['session'] for m in _member_rows(db, group_id)]
    db.execute('DELETE FROM group_members WHERE group_id=?', (group_id,))
    db.execute("UPDATE publish_groups SET status='aborted' WHERE id=?", (group_id,))
    return {'id': group_id, 'status': 'aborted', 'released_sessions': released}
