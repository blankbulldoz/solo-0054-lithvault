"""Plan, build, verify, accept and roll back a take-over from offline backups.

Vocabulary used throughout:

``older``  A complete, previously verified backup set.  It is available on the
           target host, so reading its blocks costs no cross-machine bytes.
``fresh``  A newer backup set.  Its primary root lost a block copy, so some
           blocks only survive - still verifiable - on its mirror root.
``budget`` Cross-machine bytes allowed during the stop window.

Every block needed by the rebuilt catalog is resolved to one of:

* ``local``    - a verified copy exists in the older set (shared, free);
* ``transfer`` - only the newer set has it; bytes count against ``budget``;
* ``unavailable`` - neither set has a verified copy; the point cannot be kept.

Blocks verified from the older set that the newer set also holds are counted
as *shared*: they are re-hashed on both sides and cost nothing to move.

The source backups are never written; ``Backup`` opens them read-only.
"""
from dataclasses import dataclass, field as dataclass_field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile

from .backup import Backup, block_digest
from .catalog import Catalog
from .config import Layout
from .errors import Conflict, Missing, VaultError
from .identity import digest
from .reads import read_version
from .store import Store


ROLES = ('primary', 'mirror')


def _stamp(value=None):
    value = value or datetime.now(timezone.utc)
    return value.strftime('%Y%m%dT%H%M%SZ')


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _active(backup):
    if backup is None:
        return []
    return backup.checkpoints(active_only=True)


def _pick(rows, selected, label):
    if not rows:
        raise Missing(f'{label}备份没有活动检查点')
    if selected is None:
        return max(rows, key=lambda row: row['id'])
    for row in rows:
        if str(row['id']) == str(selected) or row['name'] == selected:
            return row
    raise Missing(f'{label}备份没有活动检查点 {selected}')


@dataclass
class Account:
    shared_blocks: int = 0
    shared_bytes: int = 0
    local_blocks: int = 0
    local_bytes: int = 0
    transfer_blocks: int = 0
    transfer_bytes: int = 0
    single_copy_blocks: list = dataclass_field(default_factory=list)
    mirror_only_blocks: list = dataclass_field(default_factory=list)

    def as_dict(self):
        return dict(self.__dict__)


def _versions_needed(backup, versions):
    rows = backup.rows_for_rebuild()
    sizes = {row['digest']: row['size'] for row in rows['blocks']}
    needed = {}
    for row in rows['version_blocks']:
        if row['version'] in versions:
            if row['digest'] not in sizes:
                raise VaultError(f'元数据引用未登记的块 {row["digest"][:12]}')
            needed[row['digest']] = sizes[row['digest']]
    return needed, rows


def _scope_needed(backup, point_id, scope):
    """The version set to preserve: the target point (+current heads) or everything.

    ``checkpoint`` scope keeps the frozen members of the target point plus the
    current object heads, so the rebuilt vault immediately has a writable
    namespace.  Older, non-head history and other checkpoints are excluded: if
    their blocks need wire bytes they would silently spend budget promised to
    a specific recovery point.  Whatever is excluded is reported through
    ``dropped_metadata`` and ``abandoned_points``.
    """
    rows = backup.rows_for_rebuild()
    if scope == 'all':
        versions = {row['id'] for row in rows['versions']}
    else:
        versions = {item['version'] for item in rows['checkpoint_items']
                    if item['checkpoint'] == point_id}
        versions |= {row['version'] for row in rows['heads']}
    needed, _ = _versions_needed(backup, versions)
    return needed, versions


def _decide(digests, fresh, older):
    """Resolve each digest to a verified source and count the cost."""
    decisions = []
    account = Account()
    for key, size in sorted(digests.items()):
        states = {}
        for alias, backup in (('old', older), ('new', fresh)):
            if backup is None:
                continue
            for role in ROLES:
                states[f'{alias}.{role}'] = backup.probe_meta(role, key).state
        local = [f'{alias}.{role}' for alias in ('old',) for role in ROLES
                 if states.get(f'{alias}.{role}') == 'valid']
        wire = [f'{alias}.{role}' for alias in ('new',) for role in ROLES
                if states.get(f'{alias}.{role}') == 'valid']
        shared = bool(local) and bool(wire)
        if local:
            source, mode = local[0], 'local'
        elif wire:
            source, mode = wire[0], 'transfer'
        else:
            source, mode = None, 'unavailable'
        fallback = source is not None and source.endswith('.mirror')
        single = len(local) + len(wire) <= 1
        if shared:
            account.shared_blocks += 1
            account.shared_bytes += size
        if mode == 'local':
            account.local_blocks += 1
            account.local_bytes += size
        elif mode == 'transfer':
            account.transfer_blocks += 1
            account.transfer_bytes += size
        if fallback:
            account.mirror_only_blocks.append(key)
        if single:
            account.single_copy_blocks.append(key)
        decisions.append({'digest': key, 'size': size, 'states': states, 'mode': mode,
                          'source': source, 'shared': shared, 'fallback': fallback,
                          'single_copy': single})
    return decisions, account


def _shared_record(decisions):
    """Blocks held by both sets, with the hash-checked state on every root."""
    shared = [item for item in decisions if item['shared']]
    return {
        'count': len(shared),
        'bytes': sum(item['size'] for item in shared),
        'blocks': [{'digest': item['digest'], 'size': item['size'],
                    'states': item['states']} for item in shared],
    }


def _version_verdicts(rows, decisions):
    by_digest = {item['digest']: item for item in decisions}
    verdicts = []
    for version in rows['versions']:
        chain = [row['digest'] for row in rows['version_blocks'] if row['version'] == version['id']]
        missing = sorted({key for key in chain if by_digest[key]['mode'] == 'unavailable'})
        verdicts.append({'key': version['key'], 'version': version['id'],
                         'deleted': bool(version['deleted']), 'blocks': len(chain),
                         'missing_blocks': missing,
                         'readable': not missing})
    return verdicts


def _survey(backup, fresh, older, point, scope):
    """Inspect one active point of ``backup`` against the two byte sources."""
    needed, versions_kept = _scope_needed(backup, point['id'], scope)
    rows = backup.rows_for_rebuild()
    kept_ids = {version['id'] for version in rows['versions']} if scope == 'all' else versions_kept
    if scope == 'checkpoint':
        rows_for_verdict = {'versions': [version for version in rows['versions']
                                        if version['id'] in kept_ids],
                            'version_blocks': [row for row in rows['version_blocks']
                                               if row['version'] in kept_ids]}
    else:
        rows_for_verdict = rows
    decisions, account = _decide(needed, fresh, older)
    verdicts = _version_verdicts(rows_for_verdict, decisions)
    readable = all(verdict['readable'] for verdict in verdicts) and bool(verdicts)
    return {'required_transfer_bytes': account.transfer_bytes, 'account': account.as_dict(),
            'objects': verdicts, 'readable': readable, 'decisions': decisions,
            'versions_kept': sorted(kept_ids), 'needed': needed}


def plan(fresh_root, older_root=None, *, point=None, budget=None, scope='checkpoint',
         baseline='auto'):
    """Compute a repeatable take-over plan.  Reads only; never writes a source."""
    if scope not in ('checkpoint', 'all'):
        raise VaultError('scope 只能是 checkpoint 或 all')
    if baseline not in ('auto', 'fresh', 'old'):
        raise VaultError('baseline 只能是 auto、fresh 或 old')
    if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int) or budget < 0):
        raise VaultError('额度必须是非负整数字节')
    fresh = Backup(fresh_root) if fresh_root else None
    older = Backup(older_root) if older_root else None
    if fresh is None and older is None:
        raise VaultError('至少需要一个备份目录')
    fresh_points, old_points = _active(fresh), _active(older)
    # Cost of keeping each older point, with the fresh set still available as a
    # byte source.  When the budget forces a fallback, these decide whether the
    # chosen old point can actually be restored inside the window.
    old_candidates = {row['id']: _survey(older, fresh, older, row, scope) for row in old_points} \
        if older is not None else {}
    candidates = {row['id']: _survey(fresh, fresh, older, row, scope) for row in fresh_points}

    def fits(row):
        return candidates[row['id']]['readable'] and \
            (budget is None or candidates[row['id']]['required_transfer_bytes'] <= budget)

    if baseline == 'fresh':
        if fresh is None:
            raise Missing('没有新备份，不能选择新基线')
        target = _pick(fresh_points, point, '新')
        if not fits(target):
            raise Conflict(f'新备份检查点 {target["name"]} 存在无可信副本的块，无法完整接管')
        mode = 'fresh'
    elif baseline == 'old':
        if older is None:
            raise Missing('没有旧备份，不能选择旧基线')
        mode, target = 'old', _pick(old_points, None, '旧')
        cost = old_candidates[target['id']]['required_transfer_bytes']
        if budget is not None and cost > budget:
            raise Conflict(f'旧备份检查点 {target["name"]} 也需要 {cost} 字节，超过额度')
    else:
        chosen = None
        for row in sorted(fresh_points, key=lambda value: value['id'], reverse=True):
            if point is not None and str(point) != str(row['id']) and point != row['name']:
                continue
            if fits(row):
                chosen = row
                break
        if chosen:
            mode, target = 'fresh', chosen
        elif old_points:
            fallback = sorted(old_points, key=lambda value: value['id'], reverse=True)
            target = next((row for row in fallback
                           if budget is None or old_candidates[row['id']]['required_transfer_bytes'] <= budget),
                          None)
            if target is None:
                raise Conflict(f'新备份超额度，旧备份也无法在额度 {budget} 内接管')
            mode = 'old'
        else:
            raise Conflict('新备份无法在额度内接管，且没有可用的旧检查点')
    survey = candidates[target['id']] if mode == 'fresh' else old_candidates[target['id']]
    if mode == 'old' and budget is not None and survey['required_transfer_bytes'] > budget:
        raise Conflict(f'旧备份接管也需要 {survey["required_transfer_bytes"]} 字节，超过额度')
    account, decisions = survey['account'], survey['decisions']
    metadata_backup = fresh if mode == 'fresh' else older
    surviving = _reconcile_metadata(metadata_backup.rows_for_rebuild(), survey['needed'],
                                    set(survey['versions_kept']))['surviving_points']
    surviving_ids = {point['id'] for point in surviving}
    preserved = [{'id': point['id'], 'name': point['name']} for point in surviving]
    abandoned = []
    fresh_ids = {row['id'] for row in fresh_points}
    for row in fresh_points:
        if row['id'] in surviving_ids:
            continue
        candidate = candidates[row['id']]
        if not candidate['readable']:
            reason = '存在无可信副本的块'
        elif mode == 'old':
            reason = f'已退到旧基线；该点单独接管需 {candidate["required_transfer_bytes"]} 字节'
        elif budget is not None and candidate['required_transfer_bytes'] > budget:
            reason = f'超出额度（需 {candidate["required_transfer_bytes"]} 字节，额度 {budget}）'
        else:
            reason = '本次接管范围只保留目标检查点'
        abandoned.append({'id': row['id'], 'name': row['name'],
                          'transfer_bytes': candidate['required_transfer_bytes'],
                          'readable': candidate['readable'], 'reason': reason})
    for row in old_points:
        if mode != 'old':
            # In fresh mode the newer set is authoritative; same-named old
            # points are superseded, not "abandoned" separately.
            continue
        if row['id'] in surviving_ids:
            continue
        abandoned.append({'id': row['id'], 'name': row['name'], 'transfer_bytes': 0,
                          'readable': True, 'reason': '旧备份检查点未纳入新容器'})
    return {
        'mode': mode,
        'baseline': baseline,
        'scope': scope,
        'budget': budget,
        'target': {'id': target['id'], 'name': target['name']},
        'required_transfer_bytes': account['transfer_bytes'],
        'within_budget': budget is None or account['transfer_bytes'] <= budget,
        'account': account,
        'decisions': decisions,
        'shared_verification': _shared_record(decisions),
        'needed': dict(survey['needed']),
        'objects': survey['objects'],
        'readable': survey['readable'],
        'preserved_points': preserved,
        'abandoned_points': abandoned,
        'versions_kept': survey['versions_kept'],
        'fresh_candidates': [{'id': row['id'], 'name': row['name'],
                              'readable': candidates[row['id']]['readable'],
                              'transfer_bytes': candidates[row['id']]['required_transfer_bytes']}
                             for row in fresh_points],
        'created_at': _now(),
    }


def _write_block(root, key, data):
    if block_digest(data) != key:
        raise VaultError(f'块 {key[:12]} 复制时摘要不符')
    path = root / key[:2] / key
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.incoming')
    temporary.write_bytes(data)
    os.replace(temporary, path)


def _reconcile_metadata(rows, needed, keep_versions):
    """Keep only the versions in scope whose whole block chain is present.

    A checkpoint survives only if every member version was kept; a point whose
    blocks are missing is dropped rather than exposed as if complete, so the
    preserved/abandoned report stays truthful.
    """
    present = set(needed)
    kept_versions = [version for version in rows['versions']
                     if version['id'] in keep_versions
                     and all(row['digest'] in present for row in rows['version_blocks']
                             if row['version'] == version['id'])]
    kept_ids = {version['id'] for version in kept_versions}
    kept_points = [point for point in rows['checkpoints']
                   if all(item['version'] in kept_ids for item in rows['checkpoint_items']
                          if item['checkpoint'] == point['id'])]
    dropped_points = [point for point in rows['checkpoints']
                      if point['id'] not in {kept['id'] for kept in kept_points}]
    point_ids = {point['id'] for point in kept_points}
    kept_items = [item for item in rows['checkpoint_items']
                  if item['version'] in kept_ids and item['checkpoint'] in point_ids]
    kept_heads = [head for head in rows['heads'] if head['version'] in kept_ids]
    dropped = {'versions': sorted({version['id'] for version in rows['versions']
                                   if version['id'] in keep_versions} - kept_ids),
               'heads': sorted({head['key'] for head in rows['heads']} -
                               {head['key'] for head in kept_heads}),
               'checkpoints': [{'id': point['id'], 'name': point['name']}
                               for point in dropped_points]}
    return {'versions': kept_versions, 'version_blocks': [
        row for row in rows['version_blocks'] if row['version'] in kept_ids],
        'heads': kept_heads, 'checkpoint_items': kept_items,
        'checkpoints': kept_points,
        'holds': [hold for hold in rows['holds'] if hold['checkpoint'] in point_ids],
        'dropped': dropped,
        'surviving_points': [{'id': point['id'], 'name': point['name']}
                             for point in kept_points]}


def build(fresh_root, older_root, destination, *, point=None, budget=None,
          scope='checkpoint', baseline='auto', replace=False):
    """Materialise the plan into a fresh vault directory, atomically.

    The build is repeatable: it writes into a temporary sibling directory,
    then renames it into place.  An existing destination is refused unless
    ``replace`` is set, in which case the previous attempt is archived.
    """
    destination = Path(destination).expanduser().resolve()
    report = plan(fresh_root, older_root, point=point, budget=budget, scope=scope, baseline=baseline)
    metadata_backup = Backup(fresh_root) if report['mode'] == 'fresh' else Backup(older_root)
    fresh = Backup(fresh_root) if fresh_root else None
    older = Backup(older_root) if older_root else None

    def source_for(decision):
        alias, role = decision['source'].split('.', 1)
        return (fresh if alias == 'new' else older).probe(role, decision['digest'])

    decisions = report['decisions']
    unavailable = [item['digest'] for item in decisions if item['mode'] == 'unavailable']
    if unavailable:
        raise Conflict(f'有 {len(unavailable)} 个块没有可信副本，不能接管')
    needed = dict(report['needed'])

    if destination.exists():
        if not replace:
            raise Conflict(f'目标目录已存在：{destination}')
        archive = destination.with_name(destination.name + '.attempt-' + _stamp())
        os.replace(destination, archive)
        report['archived'] = str(archive)
    destination.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=destination.name + '.build-', dir=destination.parent))
    try:
        layout = Layout.at(scratch)
        rows = metadata_backup.rows_for_rebuild()
        copies = {'local': 0, 'transfer': 0, 'mirror_rescue': 0, 'mirrored': 0, 'bytes': 0}
        for decision in decisions:
            key = decision['digest']
            if key not in needed:
                continue
            probe = source_for(decision)
            data = probe.data
            if data is None:
                raise VaultError(f'块 {key[:12]} 在选定来源不可读')
            _write_block(layout.primary, key, data)
            copies[decision['mode']] += 1
            if decision['mode'] == 'transfer':
                copies['bytes'] += len(data)
            if decision['source'].endswith('.mirror'):
                copies['mirror_rescue'] += 1
            if decision['mode'] == 'transfer' or decision['source'].endswith('.mirror') \
                    or decision['single_copy']:
                _write_block(layout.mirror, key, data)
                copies['mirrored'] += 1
        kept = _reconcile_metadata(rows, needed, set(report['versions_kept']))
        catalog = Catalog(layout.catalog)
        with catalog.session(write=True) as db:
            for row in rows['blocks']:
                if row['digest'] in needed:
                    db.execute('INSERT INTO blocks VALUES(?,?)', (row['digest'], row['size']))
            for version in kept['versions']:
                db.execute('INSERT INTO versions(id,key,bytes,signature,deleted) VALUES(?,?,?,?,?)',
                           (version['id'], version['key'], version['bytes'],
                            version['signature'], version['deleted']))
            for row in kept['version_blocks']:
                db.execute('INSERT INTO version_blocks VALUES(?,?,?)',
                           (row['version'], row['ordinal'], row['digest']))
            for head in kept['heads']:
                db.execute('INSERT INTO heads VALUES(?,?)', (head['key'], head['version']))
            for point_row in kept['checkpoints']:
                db.execute('INSERT INTO checkpoints(id,name,status) VALUES(?,?,?)',
                           (point_row['id'], point_row['name'], point_row['status']))
            for item in kept['checkpoint_items']:
                db.execute('INSERT INTO checkpoint_items VALUES(?,?,?)',
                           (item['checkpoint'], item['key'], item['version']))
            for hold in kept['holds']:
                db.execute('INSERT INTO holds VALUES(?,?)', (hold['checkpoint'], hold['name']))
            db.execute('CREATE TABLE recovery_origin (id INTEGER PRIMARY KEY AUTOINCREMENT, '
                       'created_at TEXT NOT NULL, mode TEXT NOT NULL, point TEXT NOT NULL, '
                       'metadata_sha256 TEXT NOT NULL, budget INTEGER, transfer_bytes INTEGER NOT NULL, '
                       'scope TEXT NOT NULL, notes TEXT NOT NULL)')
            db.execute('INSERT INTO recovery_origin(created_at,mode,point,metadata_sha256,budget,'
                       'transfer_bytes,scope,notes) VALUES(?,?,?,?,?,?,?,?)',
                       (report['created_at'], report['mode'],
                        json.dumps(report['target'], ensure_ascii=False),
                        metadata_backup.catalog_sha256(), budget,
                        report['required_transfer_bytes'], scope,
                        json.dumps({'preserved': report['preserved_points'],
                                    'abandoned': report['abandoned_points']}, ensure_ascii=False)
                        )
            )
        record = {
            'created_at': report['created_at'], 'mode': report['mode'], 'target': report['target'],
            'budget': budget, 'scope': scope, 'baseline': baseline,
            'required_transfer_bytes': report['required_transfer_bytes'],
            'actual_transfer_bytes': copies['bytes'], 'account': report['account'],
            'copies': copies, 'preserved_points': report['preserved_points'],
            'abandoned_points': report['abandoned_points'],
            'fresh_candidates': report['fresh_candidates'],
            'dropped_metadata': kept['dropped'],
            'metadata_source_sha256': metadata_backup.catalog_sha256(),
            'fresh_root': str(fresh.root) if fresh else None,
            'older_root': str(older.root if older else None),
        }
        (scratch / 'takeover-plan.json').write_text(json.dumps(record, ensure_ascii=False, indent=2))
        os.replace(scratch, destination)
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    return {**report, 'destination': str(destination), 'actual_transfer_bytes': copies['bytes'],
            'copies': copies, 'dropped_metadata': kept['dropped']}


def verify(destination):
    """Read every frozen object of every active point through the new vault."""
    root = Path(destination).expanduser().resolve()
    plan_file = root / 'takeover-plan.json'
    if not plan_file.is_file():
        raise Missing(f'目标目录没有接管计划：{root}')
    pending = json.loads(plan_file.read_text())
    store = Store(Layout.at(root))
    results = []
    total_bytes = 0
    with store.catalog.session() as db:
        points = [dict(row) for row in db.execute("SELECT * FROM checkpoints WHERE status='active'")]
        for point in points:
            objects = []
            for row in db.execute('SELECT i.key, i.version FROM checkpoint_items i '
                                  'WHERE i.checkpoint=? ORDER BY i.key', (point['id'],)):
                entry, data = read_version(db, store.volumes, row['key'], row['version'])
                total_bytes += len(data)
                objects.append({'key': row['key'], 'version': entry['id'], 'bytes': len(data),
                                'sha256': digest(data),
                                'expected_bytes': entry['bytes'],
                                'expected_sha256': entry['signature'],
                                'ok': len(data) == entry['bytes']})
            results.append({'id': point['id'], 'name': point['name'], 'objects': objects,
                            'readable': all(item['ok'] for item in objects)})
        readable = all(point['readable'] for point in results)
        blocks = set()
        for row in db.execute('SELECT r.digest FROM checkpoint_items i '
                              'JOIN version_blocks r ON r.version=i.version'):
            blocks.add(row['digest'])
    report = {'verified_at': _now(), 'destination': str(root), 'target': pending['target'],
              'points': results, 'all_readable': readable, 'verified_bytes': total_bytes,
              'verified_blocks': len(blocks),
              'required_transfer_bytes': pending['required_transfer_bytes'],
              'actual_transfer_bytes': pending['actual_transfer_bytes'],
              'account': pending['account'], 'copies': pending['copies']}
    (root / 'verification.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    if not readable:
        raise Conflict('接管验证失败：至少一个冻结对象无法完整读取')
    return report


def accept(destination):
    """Seal a verified vault for writes after recording kept/dropped points."""
    root = Path(destination).expanduser().resolve()
    verification_file = root / 'verification.json'
    if not verification_file.is_file():
        raise Conflict('请先验证新容器，再开放写入')
    verification = json.loads(verification_file.read_text())
    if not verification.get('all_readable'):
        raise Conflict('验证未通过，不能开放写入')
    pending = json.loads((root / 'takeover-plan.json').read_text())
    marker = {'accepted_at': _now(), 'target': verification['target'], 'all_readable': True,
              'mode': pending['mode'],
              'required_transfer_bytes': verification['required_transfer_bytes'],
              'actual_transfer_bytes': verification['actual_transfer_bytes'],
              'account': verification['account'], 'copies': verification['copies'],
              'preserved_points': pending['preserved_points'],
              'abandoned_points': pending['abandoned_points']}
    (root / 'accept.json').write_text(json.dumps(marker, ensure_ascii=False, indent=2))
    return marker


def takeover_guard(root):
    """Return a callable that lets verified takeovers write and blocks others.

    The callable is checked on every mutating request, so a vault becomes writable
    the moment ``accept`` runs, without restarting the service.  A wrong mount
    (no take-over plan, or a plan without a verification/accept record) is
    rejected for every write.
    """
    root = Path(root).expanduser().resolve()

    def check():
        plan_file = root / 'takeover-plan.json'
        if not plan_file.is_file():
            raise Conflict('该目录没有接管计划，服务不会接收写入')
        if not serve_ready(root):
            raise Conflict('接管尚未验证并验收，服务暂不接收写入')
        return True

    return check


def takeover_status(root):
    """Describe whether a directory is a valid, sealed take-over target."""
    root = Path(root).expanduser().resolve()
    result = {'root': str(root), 'plan': False, 'verified': False, 'accepted': False,
              'ready': False, 'reason': ''}
    plan_file = root / 'takeover-plan.json'
    verification_file = root / 'verification.json'
    accept_file = root / 'accept.json'
    result['plan'] = plan_file.is_file()
    if not result['plan']:
        result['reason'] = '缺少 takeover-plan.json：不是本次构建的目标目录'
        return result
    try:
        pending = json.loads(plan_file.read_text())
    except (OSError, ValueError):
        result['reason'] = 'takeover-plan.json 不可读'
        return result
    target = pending.get('target') or {}
    result['target'] = target
    result['required_transfer_bytes'] = pending.get('required_transfer_bytes')
    result['actual_transfer_bytes'] = pending.get('actual_transfer_bytes')
    if not verification_file.is_file():
        result['reason'] = '尚未运行 verify：检查点可读性未确认'
        return result
    try:
        verification = json.loads(verification_file.read_text())
    except (OSError, ValueError):
        result['reason'] = 'verification.json 不可读'
        return result
    result['verified'] = bool(verification.get('all_readable'))
    if not result['verified']:
        result['reason'] = 'verification.json 记录验证未通过'
        return result
    if not accept_file.is_file():
        result['reason'] = '尚未运行 accept：写入仍关闭'
        return result
    try:
        marker = json.loads(accept_file.read_text())
    except (OSError, ValueError):
        result['reason'] = 'accept.json 不可读'
        return result
    result['accepted'] = bool(marker.get('all_readable'))
    result['ready'] = result['accepted'] and result['verified'] and result['plan']
    if not result['ready']:
        result['reason'] = 'accept.json 表明未验收'
    else:
        result['preserved_points'] = marker.get('preserved_points', [])
        result['abandoned_points'] = marker.get('abandoned_points', [])
    return result


def serve_ready(destination):
    """True only when the vault was verified *and* accepted for writes."""
    root = Path(destination).expanduser().resolve()
    accept_file = root / 'accept.json'
    if not accept_file.is_file():
        return False
    try:
        return bool(json.loads(accept_file.read_text()).get('all_readable'))
    except (OSError, ValueError):
        return False


def inspect_vault(destination):
    store = Store(Layout.at(destination))
    with store.catalog.session() as db:
        return {'points': [dict(row) for row in db.execute('SELECT * FROM checkpoints ORDER BY id')],
                'heads': [dict(row) for row in db.execute('SELECT * FROM heads ORDER BY key')],
                'origins': [dict(row) for row in db.execute(
                    'SELECT created_at,mode,point,budget,transfer_bytes,scope FROM recovery_origin')]}


def rollback(destination, older_root, *, point=None, scope='checkpoint', fresh_root=None,
             budget=0, replace=True):
    """Rebuild the destination from the older backup only, verify and seal it."""
    report = build(fresh_root, older_root, destination, point=point, budget=budget,
                   scope=scope, baseline='old', replace=replace)
    verification = verify(destination)
    marker = accept(destination)
    return {'rollback': True, 'destination': str(Path(destination).resolve()),
            'build': {'mode': report['mode'], 'target': report['target'],
                      'actual_transfer_bytes': report['actual_transfer_bytes'],
                      'preserved_points': report['preserved_points'],
                      'abandoned_points': report['abandoned_points']},
            'verification': verification, 'accept': marker}
