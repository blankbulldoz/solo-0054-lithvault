"""演练场景的加载与物理盘面构造。

场景 JSON 结构（examples/scenarios/*.json）：

{
  "blocks":   [{"digest": "64位摘要", "size": 100, "seed": "可选，缺省用摘要"}],
  "objects":  [{"oid": "A", "weight": 10, "blocks": ["digest", ...]}],
  "primary":  {"valid": [...], "corrupt": [...], "unreadable": [...], "missing": [...]},
  "mirror":   {"valid": [...], "missing": [...]},
  "budget":   1000,
  "exact_limit": 24
}

按摘要在对应盘目录写出 ``前两位/完整摘要`` 的真实块文件；损坏块写入错误
字节，不可读块写入后收紧权限模拟 EIO（测试结束恢复权限再清理）。
下载的外部数据不应进入这里——本模块只按清单生成演练自己的临时盘。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat

from .errors import PlanInputError
from .models import DiskLayout, ObjectSpec, PlanRequest, block_path


def _content_for(seed, size):
    """确定性生成 size 字节内容：seed 摘要循环截断，摘要由场景反算登记。"""
    base = hashlib.sha256(seed.encode()).digest()
    repeats = (size // len(base)) + 1
    return (base * repeats)[:size]


def _digest_of(seed, size):
    return hashlib.sha256(_content_for(seed, size)).hexdigest()


def build_scenario_file(path):
    path = Path(path)
    with path.open('r', encoding='utf-8') as stream:
        data = json.load(stream)
    return data


def compute_blocks(data):
    """纯内存计算场景块：seed -> (digest, size, 可信字节)，不触碰磁盘。"""
    blocks = {}
    for row in data['blocks']:
        if not isinstance(row.get('size'), int) or row['size'] <= 0:
            raise PlanInputError('存在大小非法的场景块')
        seed = row.get('seed', f"block-{row['size']}-{len(blocks)}")
        digest = hashlib.sha256(_content_for(seed, row['size'])).hexdigest()
        declared = row.get('digest')
        if declared and declared != digest:
            raise PlanInputError(f'块 seed={seed} 的摘要与声明不一致，请改为 {digest}')
        blocks[digest] = {'digest': digest, 'size': row['size'], 'seed': seed,
                          '_good': _content_for(seed, row['size'])}
    if len(blocks) != len(data['blocks']):
        raise PlanInputError('场景块摘要重复')
    return blocks


def materialize(data, workdir, *, exist_ok=False):
    """在 workdir 下生成 primary/ 与 mirror/ 两块物理盘。

    场景块用 ``seed`` 确定性生成内容，登记摘要在装载时反算并覆盖，
    保证盘上字节与摘要严格一致；坏块则在写入后破坏内容或收紧权限。

    目录里已有块文件时默认拒绝覆盖，避免把执行后的真实盘面重新铺掉；
    仅当 ``exist_ok=True`` 且目录为空时才铺盘。
    """
    workdir = Path(workdir)
    primary = workdir / 'primary'
    mirror = workdir / 'mirror'
    primary.mkdir(parents=True, exist_ok=True)
    mirror.mkdir(parents=True, exist_ok=True)
    existing = list(primary.glob('*/*')) + list(mirror.glob('*/*'))
    if existing and not exist_ok:
        raise PlanInputError(
            f'{workdir} 已存在块文件，拒绝覆盖；如需重新铺盘请清空目录')

    blocks = compute_blocks(data)

    def place(role, root, mapping):
        for state, names in mapping.items():
            for value in names:
                digest = _resolve(value, blocks)
                target = block_path(root, digest)
                target.parent.mkdir(parents=True, exist_ok=True)
                good = blocks[digest]['_good']
                if state == 'valid':
                    payload = good
                elif state == 'corrupt':
                    payload = b'X' + good[1:] if len(good) > 1 else b'X'
                elif state == 'unreadable':
                    payload = good  # 字节先写好，再用权限模拟读取失败
                elif state == 'missing':
                    continue
                else:
                    raise PlanInputError(f'未知盘面状态 {state}')
                target.write_bytes(payload)
                if state == 'unreadable':
                    os.chmod(target, 0o000)

    place('primary', primary, data.get('primary', {}))
    place('mirror', mirror, data.get('mirror', {}))
    return DiskLayout.at(primary, mirror), blocks


def _resolve(value, blocks):
    """场景清单允许直接写摘要，也允许写 seed 名称，统一解析为摘要。"""
    if value in blocks:
        return value
    for digest, row in blocks.items():
        if row.get('seed') == value:
            return digest
    raise PlanInputError(f'引用了不存在的块 {value}')


def make_request(data, blocks):
    sizes = {digest: row['size'] for digest, row in blocks.items()}
    specs = []
    for row in data['objects']:
        digests = [_resolve(value, blocks) for value in row['blocks']]
        specs.append(ObjectSpec.create(
            row['oid'], row['weight'], digests, sizes))
    return PlanRequest.create(
        specs, data['budget'],
        exact_limit=data.get('exact_limit', 24),
        large_threshold=data.get('large_threshold', 60))


def request_from_file(path):
    """只读场景 JSON 并构造 PlanRequest，不写任何物理盘。"""
    data = build_scenario_file(path)
    return make_request(data, compute_blocks(data))


def restore_permissions(workdir):
    """收回场景中 0o000 的坏块权限，便于 TemporaryDirectory 清理。"""
    for path in Path(workdir).rglob('*'):
        if path.is_file() and not os.access(path, os.R_OK):
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
