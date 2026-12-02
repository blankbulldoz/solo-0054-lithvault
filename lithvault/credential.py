"""离线可交付、可重验的回收凭据。

预览回收后，凭据把当时所用的目录状态和盘面清单各算出一个校验值，
连同候选块的默克尔根一起作为可信交接内容。值班员没有原仓也能：
- 用整批交接材料重算候选版本、候选块和每盘可释放字节；
- 把单个争议块的证据交给同事，对照候选根单独复核。

命令行可脱离服务进程复核交接文件：
    python3 -m lithvault.credential verify 交接.json
    python3 -m lithvault.credential extract 交接.json 块摘要 > 证据.json
    python3 -m lithvault.credential block 证据.json
"""
import argparse
import json
import sys

from .errors import Conflict, Missing, VaultError
from .identity import block_id, digest, fingerprint
from .reachability import candidates, replay, snapshot

FORMAT = 1

_CATALOG_SHAPE = {
    'heads': (str, int),
    'checkpoints': (int, str, int),
    'uploads': (str, int, str),
    'versions': (int, str, int, int),
    'version_blocks': (int, int, str),
    'blocks': (str, int),
}


def _checksum(value):
    if not isinstance(value, str) or len(value) != 64 or any(c not in '0123456789abcdef' for c in value):
        raise VaultError('凭据校验值必须是小写 SHA-256')
    return value


def _leaf(entry):
    return fingerprint(entry)


def _node(left, right):
    return digest((left + right).encode())


def _levels(entries):
    rows = [[_leaf(entry) for entry in entries]]
    while len(rows[-1]) > 1:
        row = rows[-1]
        rows.append([_node(row[index], row[index + 1] if index + 1 < len(row) else row[index])
                     for index in range(0, len(row), 2)])
    return rows


def _root(entries):
    rows = _levels(entries)
    return rows[-1][0] if rows[0] else fingerprint([])


def _path(rows, index):
    steps = []
    for row in rows[:-1]:
        sibling = index ^ 1
        steps.append({'position': 'left' if sibling < index else 'right',
                      'digest': row[sibling] if sibling < len(row) else row[index]})
        index //= 2
    return steps


def _fold(entry, steps):
    value = _leaf(entry)
    for step in steps:
        left, right = (step['digest'], value) if step['position'] == 'left' else (value, step['digest'])
        value = _node(left, right)
    return value


def _releasable(blocks, roles):
    return {role: sum(entry['locations'].get(role, 0) for entry in blocks) for role in roles}


def issue(db, volumes, selected):
    plan = db.execute('SELECT * FROM plans WHERE id=?', (selected,)).fetchone()
    if not plan:
        raise Missing('回收计划不存在')
    result = candidates(db, volumes)
    if plan['basis'] != fingerprint(result):
        raise Conflict('回收对象或磁盘位置已变化，请重新预览')
    material = {'catalog': snapshot(db), 'inventory': volumes.inventory(), 'candidates': result}
    credential = {
        'format': FORMAT,
        'plan': selected,
        'basis': plan['basis'],
        'catalog': fingerprint(material['catalog']),
        'inventory': fingerprint(material['inventory']),
        'root': _root(result['blocks']),
        'versions': len(result['versions']),
        'blocks': len(result['blocks']),
        'releasable': _releasable(result['blocks'], volumes.roots),
    }
    return {'credential': credential, 'material': material}


def _locations(value):
    if not isinstance(value, dict) or any(not isinstance(role, str) or type(size) is not int or size < 0
                                          for role, size in value.items()):
        raise VaultError('候选块位置结构无效')


def _preview(value):
    if not isinstance(value, dict) or not isinstance(value.get('versions'), list) \
            or any(type(version) is not int for version in value['versions']) \
            or not isinstance(value.get('blocks'), list):
        raise VaultError('交接材料预览清单结构无效')
    for entry in value['blocks']:
        if not isinstance(entry, dict):
            raise VaultError('交接材料预览清单结构无效')
        _checksum(entry.get('digest'))
        _locations(entry.get('locations'))


def _open(package):
    if not isinstance(package, dict):
        raise VaultError('回收凭据需要 JSON 对象')
    credential = package.get('credential')
    material = package.get('material')
    if not isinstance(credential, dict) or not isinstance(material, dict):
        raise VaultError('回收凭据材料结构不完整')
    if credential.get('format') != FORMAT:
        raise VaultError('回收凭据格式不受支持')
    if not isinstance(credential.get('plan'), str):
        raise VaultError('回收凭据缺少计划编号')
    for name in ('basis', 'catalog', 'inventory', 'root'):
        _checksum(credential.get(name))
    for name in ('versions', 'blocks'):
        if type(credential.get(name)) is not int or credential[name] < 0:
            raise VaultError('回收凭据候选计数无效')
    releasable = credential.get('releasable')
    if not isinstance(releasable, dict) or not releasable \
            or any(not isinstance(role, str) or type(size) is not int or size < 0
                   for role, size in releasable.items()):
        raise VaultError('回收凭据可释放字节无效')
    catalog = material.get('catalog')
    if not isinstance(catalog, dict):
        raise VaultError('交接材料缺少目录状态')
    for name, shape in _CATALOG_SHAPE.items():
        rows = catalog.get(name)
        if not isinstance(rows, list) or any(
                not isinstance(row, list) or len(row) != len(shape)
                or any(type(value) is not kind for value, kind in zip(row, shape)) for row in rows):
            raise VaultError(f'交接材料目录状态 {name} 结构无效')
    inventory = material.get('inventory')
    if not isinstance(inventory, dict):
        raise VaultError('交接材料缺少盘面清单')
    for key, copies in inventory.items():
        _checksum(key)
        _locations(copies)
    _preview(material.get('candidates'))
    return credential, material


def verify(package):
    """整批复核：从交接材料重算候选与每盘可释放字节，并对照可信校验值。"""
    credential, material = _open(package)
    if fingerprint(material['catalog']) != credential['catalog']:
        raise VaultError('交接材料与可信目录校验值不符')
    if fingerprint(material['inventory']) != credential['inventory']:
        raise VaultError('交接材料与可信盘面校验值不符')
    if fingerprint(material['candidates']) != credential['basis']:
        raise VaultError('交接材料中的预览清单与可信基准不符')
    result = replay(material['catalog'], material['inventory'])
    if result != material['candidates']:
        raise VaultError('交接材料重算的候选与预览清单不符')
    if len(result['versions']) != credential['versions'] or len(result['blocks']) != credential['blocks']:
        raise VaultError('重算的候选计数与凭据不符')
    if _root(result['blocks']) != credential['root']:
        raise VaultError('重算的候选块默克尔根与凭据不符')
    releasable = _releasable(result['blocks'], credential['releasable'])
    if releasable != credential['releasable']:
        raise VaultError('重算的每盘可释放字节与凭据不符')
    return {'plan': credential['plan'], 'versions': result['versions'],
            'blocks': result['blocks'], 'releasable': releasable}


def extract(package, key):
    """从整批材料中取出单个候选块的证据，供同事单独复核。"""
    credential, material = _open(package)
    key = block_id(key)
    entries = material['candidates']['blocks']
    index = next((position for position, entry in enumerate(entries) if entry['digest'] == key), None)
    if index is None:
        raise Missing('该块不在回收候选中')
    return {
        'format': FORMAT,
        'plan': credential['plan'],
        'credential': credential,
        'evidence': {'index': index, 'block': entries[index], 'path': _path(_levels(entries), index)},
    }


def verify_block(proof):
    """复核单块证据：块条目经默克尔路径必须回到凭据中的候选根。"""
    if not isinstance(proof, dict) or proof.get('format') != FORMAT:
        raise VaultError('单块证据格式不受支持')
    credential = proof.get('credential')
    if not isinstance(credential, dict) or credential.get('format') != FORMAT:
        raise VaultError('单块证据缺少可信凭据')
    _checksum(credential.get('root'))
    evidence = proof.get('evidence')
    if not isinstance(evidence, dict):
        raise VaultError('单块证据结构不完整')
    entry = evidence.get('block')
    if not isinstance(entry, dict):
        raise VaultError('单块证据结构不完整')
    _checksum(entry.get('digest'))
    _locations(entry.get('locations'))
    steps = evidence.get('path')
    if not isinstance(steps, list):
        raise VaultError('单块证据路径结构无效')
    for step in steps:
        if not isinstance(step, dict) or step.get('position') not in ('left', 'right'):
            raise VaultError('单块证据路径结构无效')
        _checksum(step.get('digest'))
    if _fold(entry, steps) != credential['root']:
        raise VaultError('单块证据与凭据候选根不符')
    return {'plan': credential.get('plan'), 'block': entry}


def _load(path):
    try:
        with open(path, encoding='utf-8') as stream:
            return json.load(stream)
    except OSError as exc:
        raise VaultError(f'凭据文件无法读取：{exc}') from exc
    except ValueError as exc:
        raise VaultError('凭据文件不是有效 JSON') from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description='离线复核回收凭据')
    commands = parser.add_subparsers(dest='command', required=True)
    batch = commands.add_parser('verify', help='整批复核交接材料')
    batch.add_argument('package', help='凭据与交接材料 JSON')
    single = commands.add_parser('extract', help='从交接材料导出单块证据')
    single.add_argument('package', help='凭据与交接材料 JSON')
    single.add_argument('digest', help='候选块 SHA-256')
    proof = commands.add_parser('block', help='复核单块证据')
    proof.add_argument('proof', help='单块证据 JSON')
    options = parser.parse_args(argv)
    try:
        if options.command == 'verify':
            result = verify(_load(options.package))
        elif options.command == 'extract':
            result = extract(_load(options.package), options.digest)
        else:
            result = verify_block(_load(options.proof))
    except VaultError as exc:
        parser.exit(1, f'复核失败：{exc}\n')
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write('\n')


if __name__ == '__main__':
    main()
