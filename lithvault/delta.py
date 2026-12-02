"""差量多卷交付与离线恢复。

两次检查点（before -> after）之间的增量按内容引用规划，面向断网机房：

1. 旧介质上保存的是若干 *完整对象*（原始字节 + 旧索引）。若新检查点中的对象
   与旧介质对象字节完全相同、只是分块边界变化，恢复端可按新版本的块尺寸重新
   切片并逐块核验，无需运输任何字节。
2. 旧完整对象中恰好能切出的同摘要块（例如新旧检查点共用、边界也未变的块），
   同样可以直接从旧介质对应偏移提取。
3. 其余唯一块按 SHA-256 去重后装入自描述卷。每个卷有硬字节上限，上限按
   *整个卷文件* 计算，随卷索引（卷头 JSON）的字节一并计入；装箱时逐个候选块
   序列化预期卷头并核对帧长，索引放不下就换卷，因此不会出现“只算载荷”的
   超限。
4. 卷文件可乱序到达：每个卷头自带卷号、交付标识和索引摘要，扫描目录即可按
   卷号重组。恢复端必须核完目标检查点的全部必需引用（旧介质派生块 + 各卷
   块，逐块重算摘要）后才物化检查点；缺卷或任一块不可信时返回结构化缺口，
   且不创建恢复仓。

卷容器布局（小端）::

    magic(8) = b'LTHVL001' | header_len(uint32) | header_utf8(json) | payload

payload 为索引条目按 offset/length 描述的连续块字节。
"""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import checkpoints, reads
from .config import Layout
from .errors import VaultError
from .identity import digest, fingerprint
from .store import Store
from .versioning import blocks_for

DELIVERY_FORMAT = 'lithvault-delta/1'
VOLUME_FORMAT = 'lithvault-volume/1'
OLD_MEDIA_FORMAT = 'lithvault-old-media/1'
RECEIPT_FORMAT = 'lithvault-recovery/1'

VOLUME_MAGIC = b'LTHVL001'
VOLUME_SUFFIX = '.lvol'
HEADER_LEN_BYTES = 4
PREFIX_BYTES = len(VOLUME_MAGIC) + HEADER_LEN_BYTES  # 12
MAX_HEADER_BYTES = 64 * 1024 * 1024


class DeltaError(VaultError):
    """差量交付或离线恢复的通用错误。"""

    def __init__(self, message, status=400):
        super().__init__(message, status)


class DeliveryIncomplete(DeltaError):
    """必需引用尚未核完，不能交付检查点；report 描述全部缺口。"""

    def __init__(self, report):
        self.report = report
        missing = report.get('missing_volumes', [])
        unresolved = report.get('unresolved', [])
        detail = []
        if missing:
            detail.append(f'缺卷 {missing}')
        if unresolved:
            detail.append(f'{len(unresolved)} 个块引用未核实')
        super().__init__('检查点必需引用未核完，拒绝交付：' + '，'.join(detail), 409)


class SpaceBudgetExceeded(DeltaError):
    def __init__(self, projected, budget):
        self.projected = projected
        self.budget = budget
        super().__init__(f'恢复峰值空间 {projected} 字节超过预算 {budget} 字节', 413)


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode('utf-8')


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def measure_tree(path) -> int:
    """统计目录下所有常规文件的字节数（不存在按 0）。"""
    root = Path(path)
    if not root.exists():
        return 0
    total = 0
    for child in root.rglob('*'):
        try:
            if child.is_file():
                total += child.stat().st_size
        except OSError:
            continue
    return total


# ---------------------------------------------------------------------------
# 旧介质（完整对象 + 索引）
# ---------------------------------------------------------------------------

@dataclass
class OldMedia:
    root: Path
    entries: list[dict]
    _cache: dict[str, bytes] | None = None

    def __post_init__(self):
        if self._cache is None:
            self._cache = {}

    def entry(self, old_id=None, file=None, sha256=None) -> dict:
        for item in self.entries:
            if (old_id is not None and item['id'] == old_id) or \
               (file is not None and item['file'] == file) or \
               (sha256 is not None and item['sha256'] == sha256):
                return item
        raise DeltaError(f'旧介质索引中找不到对象（id={old_id}, file={file}, sha={sha256}）')

    def read(self, entry: dict) -> bytes:
        key = entry['id']
        if key in self._cache:
            return self._cache[key]
        path = self.root / entry['file']
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise DeltaError(f'旧介质对象不可读：{path}') from exc
        if len(data) != entry['bytes'] or digest(data) != entry['sha256']:
            raise DeltaError(f'旧介质对象内容校验失败：{entry["file"]}')
        self._cache[key] = data
        return data

    def extract(self, source: dict, block_digest: str) -> bytes:
        """按计划中的偏移从旧完整对象切出块并核验摘要。"""
        entry = self.entry(old_id=source.get('old_id'), file=source.get('file'))
        data = self.read(entry)
        offset = int(source['offset'])
        length = int(source['length'])
        span = data[offset:offset + length]
        if len(span) != length or digest(span) != block_digest:
            raise DeltaError(f'旧介质派生块 {block_digest[:12]} 校验失败')
        return span


def write_old_media(directory, items) -> dict:
    """把完整对象字节写入旧介质目录并生成 old-index.json。

    items 为 ``{'key': str?, 'version': int?, 'data': bytes}`` 可迭代对象。
    """
    root = Path(directory)
    objects_dir = root / 'objects'
    objects_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    for index, item in enumerate(items, start=1):
        data = item['data']
        object_id = f'old-{index:04d}'
        relative = f'objects/{object_id}.bin'
        (objects_dir / f'{object_id}.bin').write_bytes(data)
        entries.append({'id': object_id, 'file': relative, 'bytes': len(data),
                        'sha256': digest(data), 'key': item.get('key'),
                        'version': item.get('version')})
    index = {'format': OLD_MEDIA_FORMAT, 'created_at': now_iso(), 'objects': entries}
    tmp = root / '.old-index.json.tmp'
    tmp.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, root / 'old-index.json')
    return index


def load_old_media(directory) -> OldMedia:
    root = Path(directory)
    if not root.exists():
        raise DeltaError(f'旧介质目录不存在：{root}')
    index_path = root / 'old-index.json'
    if index_path.is_file():
        try:
            index = json.loads(index_path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise DeltaError(f'旧介质索引无法解析：{index_path}') from exc
        if index.get('format') != OLD_MEDIA_FORMAT or not isinstance(index.get('objects'), list):
            raise DeltaError('旧介质索引格式不受支持')
        entries = []
        for item in index['objects']:
            if not all(k in item for k in ('id', 'file', 'bytes', 'sha256')):
                raise DeltaError('旧介质索引条目缺少字段')
            if not (root / item['file']).is_file():
                raise DeltaError(f'旧介质对象文件缺失：{item["file"]}')
            entries.append(dict(item))
        return OldMedia(root=root, entries=entries)
    # 没有索引时退化为扫描 *.bin（含 objects/ 子目录），按内容登记。
    files = set(root.glob('*.bin'))
    objects_dir = root / 'objects'
    if objects_dir.is_dir():
        files |= set(objects_dir.glob('*.bin'))
    entries = []
    for index, path in enumerate(sorted(files), start=1):
        data = path.read_bytes()
        relative = path.relative_to(root).as_posix()
        entries.append({'id': f'old-{index:04d}', 'file': relative,
                        'bytes': len(data), 'sha256': digest(data)})
    return OldMedia(root=root, entries=entries)


def export_old_media(db, volumes, checkpoint_id, out_dir, keys=None):
    """从源仓检查点导出若干 *完整对象* 作为旧介质（默认导出全部）。"""
    point = checkpoints.active(db, checkpoint_id)
    wanted = set(keys) if keys is not None else None
    items = []
    exported = []
    for entry in checkpoints.items(db, checkpoint_id):
        if wanted is not None and entry['key'] not in wanted:
            continue
        _, data = reads.read_version(db, volumes, entry['key'], entry['id'])
        items.append({'key': entry['key'], 'version': entry['id'], 'data': data})
        exported.append({'key': entry['key'], 'version': entry['id'],
                         'bytes': len(data), 'sha256': digest(data)})
    index = write_old_media(out_dir, items)
    return {'dir': str(Path(out_dir)), 'checkpoint': {'id': point['id'], 'name': point['name']},
            'objects': index['objects']}


# ---------------------------------------------------------------------------
# 差量规划：两次检查点 + 旧介质覆盖分析
# ---------------------------------------------------------------------------

def _block_bytes(volumes, block_digest: str) -> bytes:
    _, data = reads.valid_source(volumes, block_digest)
    return data


def build_plan(db, volumes, before_id, after_id, old_media):
    """生成 after 检查点相对旧介质的引用规划（不装箱、不写卷）。"""
    before = checkpoints.active(db, before_id)
    after = checkpoints.active(db, after_id)
    old = old_media if isinstance(old_media, OldMedia) else load_old_media(old_media)

    old_by_sha = {item['sha256']: item for item in old.entries}
    plan_objects = []
    resolution: dict[str, dict] = {}
    first_seen: list[str] = []

    for entry in checkpoints.items(db, after_id):
        key, version_id = entry['key'], entry['id']
        version_row, object_data = reads.read_version(db, volumes, key, version_id)
        object_sha = digest(object_data)
        block_rows = [(b['digest'], b['size']) for b in blocks_for(db, version_id)]
        blocks = []
        for ordinal, (block_digest, size) in enumerate(block_rows):
            blocks.append({'ordinal': ordinal, 'digest': block_digest, 'size': size,
                           'origin': 'ship', 'source': None})
            if block_digest not in resolution:
                resolution[block_digest] = {'kind': 'ship'}
                first_seen.append(block_digest)

        old_whole = old_by_sha.get(object_sha)
        coverage = 'delta'
        if old_whole is not None:
            # 字节完全相同、分块边界可能不同：按新版本的块尺寸在旧完整对象上切片。
            coverage = 'old-rechunk'
            old_data = old.read(old_whole)
            cursor = 0
            for block in blocks:
                length = block['size']
                span = old_data[cursor:cursor + length]
                if len(span) != length or digest(span) != block['digest']:
                    raise DeltaError(
                        f'对象 {key} 与旧介质字节一致但新分块无法在旧对象上核验')
                source = {'kind': 'old-rechunk', 'old_id': old_whole['id'],
                          'file': old_whole['file'], 'offset': cursor, 'length': length}
                block['origin'] = 'old'
                block['source'] = source
                resolution[block['digest']] = source
                cursor += length
            if cursor != version_row['bytes']:
                raise DeltaError(f'对象 {key} 分块长度与对象字节数不一致')
        else:
            # 逐块尝试在旧完整对象中定位同摘要字节（覆盖“边界未变的共用块”）。
            for block in blocks:
                if block['origin'] == 'old':
                    continue
                block_digest = block['digest']
                source = resolution.get(block_digest)
                if source and source.get('kind', '').startswith('old'):
                    block['origin'] = 'old'
                    block['source'] = source
                    continue
                payload = _block_bytes(volumes, block_digest)
                located = None
                for old_entry in old.entries:
                    old_data = old.read(old_entry)
                    offset = old_data.find(payload)
                    if offset >= 0 and old_data[offset:offset + len(payload)] == payload:
                        located = {'kind': 'old-slice', 'old_id': old_entry['id'],
                                   'file': old_entry['file'], 'offset': offset,
                                   'length': block['size']}
                        break
                if located is not None:
                    block['origin'] = 'old'
                    block['source'] = located
                    resolution[block_digest] = located

        plan_objects.append({'key': key, 'version': version_id,
                             'bytes': version_row['bytes'], 'sha256': object_sha,
                             'coverage': coverage, 'blocks': blocks})

    required = [{'digest': d,
                 'size': next(b['size'] for obj in plan_objects for b in obj['blocks']
                              if b['digest'] == d)} for d in first_seen]
    old_blocks = [d for d in first_seen if resolution[d].get('kind', '').startswith('old')]
    ship_blocks = [d for d in first_seen if resolution[d].get('kind') == 'ship']
    size_by_digest = {item['digest']: item['size'] for item in required}
    old_object_covered = sum(1 for obj in plan_objects if obj['coverage'] == 'old-rechunk')

    return {
        'format': DELIVERY_FORMAT,
        'before': {'id': before['id'], 'name': before['name']},
        'after': {'id': after['id'], 'name': after['name']},
        'old_media': {'objects': [{'id': e['id'], 'file': e['file'], 'bytes': e['bytes'],
                                   'sha256': e['sha256'], 'key': e.get('key'),
                                   'version': e.get('version')} for e in old.entries]},
        'objects': plan_objects,
        'required': required,
        'old_blocks': old_blocks,
        'ship_blocks': ship_blocks,
        'stats': {
            'objects': len(plan_objects),
            'object_bytes': sum(obj['bytes'] for obj in plan_objects),
            'required_blocks': len(required),
            'old_blocks': len(old_blocks),
            'ship_blocks': len(ship_blocks),
            'ship_bytes': sum(size_by_digest[d] for d in ship_blocks),
            'old_object_covered': old_object_covered,
        },
    }


# ---------------------------------------------------------------------------
# 卷容器与装箱（索引计入硬上限）
# ---------------------------------------------------------------------------

def _index_object(entries: list[dict]) -> dict:
    return {'entries': [{'digest': e['digest'], 'size': e['size'],
                         'offset': e['offset'], 'length': e['length']} for e in entries]}


def _make_header(delivery_id: str, number: int, cap: int, entries: list[dict]) -> dict:
    index = _index_object(entries)
    return {'format': VOLUME_FORMAT, 'delivery_id': delivery_id, 'volume': number,
            'cap': cap, 'index': index, 'index_sha256': digest(canonical(index))}


def _header_bytes(header: dict) -> bytes:
    return json.dumps(header, ensure_ascii=False, separators=(',', ':')).encode('utf-8')


def _frame_size(number: int, cap: int, entries: list[dict], payload_bytes: int,
                delivery_id: str) -> int:
    return PREFIX_BYTES + len(_header_bytes(_make_header(delivery_id, number, cap, entries))) + payload_bytes


def _assign_bins(plan: dict, cap: int, delivery_id: str) -> list[dict]:
    """首次适应装箱；每次候选都按含索引的完整帧核对硬上限。"""
    if type(cap) is not int or cap <= 0:
        raise DeltaError('卷上限必须是正整数字节数')
    size_by_digest = {item['digest']: item['size'] for item in plan['required']}
    bins: list[dict] = []
    for block_digest in plan['ship_blocks']:
        size = size_by_digest[block_digest]
        placed = False
        for bin_ in bins:
            entry = {'digest': block_digest, 'size': size,
                     'offset': bin_['payload'], 'length': size}
            prospective = bin_['entries'] + [entry]
            if _frame_size(bin_['number'], cap, prospective,
                           bin_['payload'] + size, delivery_id) <= cap:
                bin_['entries'].append(entry)
                bin_['payload'] += size
                placed = True
                break
        if placed:
            continue
        number = len(bins) + 1
        entry = {'digest': block_digest, 'size': size, 'offset': 0, 'length': size}
        if _frame_size(number, cap, [entry], size, delivery_id) > cap:
            raise DeltaError(
                f'块 {block_digest[:12]}（{size} 字节）连同随卷索引超过单卷硬上限 {cap} 字节，'
                '请调大卷上限或缩小分块', 413)
        bins.append({'number': number, 'entries': [entry], 'payload': size})
    return bins


def pack_volumes(plan, db, volumes, out_dir, cap, *, delivery_id=None):
    """把 plan 中需要运输的块写入若干硬上限卷并生成 delivery.json。"""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    if delivery_id is None:
        delivery_id = fingerprint(
            {'before': plan['before'], 'after': plan['after'], 'cap': cap,
             'objects': [{'key': o['key'], 'version': o['version'],
                          'blocks': [(b['digest'], b['size'], b['origin']) for b in o['blocks']]}
                         for o in plan['objects']]})
    bins = _assign_bins(plan, cap, delivery_id)

    volume_records = []
    block_location: dict[str, int] = {}
    for bin_ in bins:
        number = bin_['number']
        header = _make_header(delivery_id, number, cap, bin_['entries'])
        header_payload = _header_bytes(header)
        final_name = f'vol-{number:04d}{VOLUME_SUFFIX}'
        final_path = out / final_name
        fd, tmp_name = tempfile.mkstemp(prefix=f'.vol-{number:04d}-', suffix='.tmp', dir=out)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(VOLUME_MAGIC)
                stream.write(struct.pack('<I', len(header_payload)))
                stream.write(header_payload)
                for entry in bin_['entries']:
                    _, data = reads.valid_source(volumes, entry['digest'])
                    if len(data) != entry['length'] or digest(data) != entry['digest']:
                        raise DeltaError(f'待装箱块 {entry["digest"][:12]} 内容校验失败')
                    stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, final_path)
            for directory in (out,):
                descriptor = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

        actual_bytes = final_path.stat().st_size
        expected_bytes = PREFIX_BYTES + len(header_payload) + bin_['payload']
        if actual_bytes != expected_bytes or actual_bytes > cap:
            raise DeltaError(f'卷 {number} 帧长核算异常：{actual_bytes} vs {expected_bytes}，上限 {cap}')
        record = {'number': number, 'file': final_name, 'bytes': actual_bytes,
                  'header_bytes': len(header_payload), 'prefix_bytes': PREFIX_BYTES,
                  'payload_bytes': bin_['payload'], 'index_sha256': header['index_sha256'],
                  'blocks': [e['digest'] for e in bin_['entries']],
                  'entries': bin_['entries']}
        volume_records.append(record)
        for block_digest in record['blocks']:
            block_location[block_digest] = number

    manifest = {**plan,
                'format': DELIVERY_FORMAT,
                'delivery_id': delivery_id,
                'created_at': now_iso(),
                'cap': cap,
                'volumes': volume_records,
                'block_location': block_location,
                'pack_stats': {'volume_count': len(volume_records),
                               'volume_bytes': sum(v['bytes'] for v in volume_records),
                               'index_bytes': sum(v['header_bytes'] for v in volume_records),
                               'payload_bytes': sum(v['payload_bytes'] for v in volume_records),
                               'max_volume_bytes': max((v['bytes'] for v in volume_records), default=0)}}
    manifest_path = out / 'delivery.json'
    tmp_manifest = out / '.delivery.json.tmp'
    tmp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp_manifest, manifest_path)
    return manifest


def create_delivery(db, volumes, before_id, after_id, old_media_dir, out_dir, cap):
    """Store 物理动作：规划并装箱一次完整差量交付。"""
    plan = build_plan(db, volumes, before_id, after_id, old_media_dir)
    return pack_volumes(plan, db, volumes, out_dir, cap)


# ---------------------------------------------------------------------------
# 卷读取、乱序收集与引用核验
# ---------------------------------------------------------------------------

@dataclass
class Volume:
    path: Path
    header: dict

    @property
    def number(self) -> int:
        return int(self.header['volume'])

    @property
    def delivery_id(self) -> str:
        return self.header['delivery_id']

    @property
    def cap(self) -> int:
        return int(self.header['cap'])

    @property
    def entries(self) -> list[dict]:
        return self.header['index']['entries']

    @property
    def payload_start(self) -> int:
        return PREFIX_BYTES + self._header_len

    @property
    def size(self) -> int:
        return self.path.stat().st_size

    def _load_header(self):
        with self.path.open('rb') as stream:
            prefix = stream.read(PREFIX_BYTES)
            if len(prefix) < PREFIX_BYTES or prefix[:len(VOLUME_MAGIC)] != VOLUME_MAGIC:
                raise DeltaError(f'不是砾仓卷文件：{self.path}')
            header_len = struct.unpack('<I', prefix[len(VOLUME_MAGIC):PREFIX_BYTES])[0]
            if header_len <= 0 or header_len > MAX_HEADER_BYTES:
                raise DeltaError(f'卷头长度异常：{self.path}')
            raw = stream.read(header_len)
            if len(raw) != header_len:
                raise DeltaError(f'卷头不完整：{self.path}')
        try:
            header = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, ValueError) as exc:
            raise DeltaError(f'卷头 JSON 无法解析：{self.path}') from exc
        if header.get('format') != VOLUME_FORMAT or not isinstance(header.get('index'), dict):
            raise DeltaError(f'卷格式标识不符：{self.path}')
        if digest(canonical(header['index'])) != header.get('index_sha256'):
            raise DeltaError(f'随卷索引摘要不匹配，卷可能损坏：{self.path}')
        entries = header['index']['entries']
        cursor = 0
        for entry in entries:
            if entry['offset'] != cursor or entry['length'] <= 0:
                raise DeltaError(f'卷索引条目偏移不连续：{self.path}')
            cursor += entry['length']
        if PREFIX_BYTES + header_len + cursor > self.path.stat().st_size:
            raise DeltaError(f'卷载荷被截断：{self.path}')
        self._header_len = header_len
        self.header = header
        return header

    def read_block(self, block_digest: str) -> bytes:
        for entry in self.entries:
            if entry['digest'] == block_digest:
                with self.path.open('rb') as stream:
                    stream.seek(self.payload_start + entry['offset'])
                    data = stream.read(entry['length'])
                if len(data) != entry['length'] or digest(data) != block_digest:
                    raise DeltaError(f'卷 {self.number} 中块 {block_digest[:12]} 校验失败')
                return data
        raise DeltaError(f'卷 {self.number} 索引中没有块 {block_digest[:12]}')


def read_volume(path) -> Volume:
    volume = Volume(path=Path(path), header={})
    volume._load_header()
    return volume


def volume_paths(directory) -> list[Path]:
    root = Path(directory)
    if not root.exists():
        return []
    if root.is_file():
        return [root]
    paths = sorted(root.glob(f'*{VOLUME_SUFFIX}'))
    sub = root / 'volumes'
    if sub.is_dir():
        paths += sorted(sub.glob(f'*{VOLUME_SUFFIX}'))
    return paths


def scan_paths(paths) -> dict[int, Volume]:
    received: dict[int, Volume] = {}
    for raw in paths:
        volume = read_volume(raw)
        existing = received.get(volume.number)
        if existing is not None:
            if existing.delivery_id != volume.delivery_id or \
                    existing.header.get('index_sha256') != volume.header.get('index_sha256'):
                raise DeltaError(f'卷号 {volume.number} 出现内容冲突的副本')
            continue
        received[volume.number] = volume
    return received


def collect_volumes(*directories) -> dict[int, Volume]:
    paths = []
    for directory in directories:
        if directory:
            paths.extend(volume_paths(directory))
    return scan_paths(paths)


def load_manifest(delivery_dir) -> dict:
    path = Path(delivery_dir) / 'delivery.json'
    try:
        manifest = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError as exc:
        raise DeltaError(f'缺少交付清单 delivery.json：{path}') from exc
    except (OSError, ValueError) as exc:
        raise DeltaError(f'交付清单无法解析：{path}') from exc
    if manifest.get('format') != DELIVERY_FORMAT or 'objects' not in manifest:
        raise DeltaError('交付清单格式不受支持')
    return manifest


def peak_space_report(manifest: dict, received: dict[int, Volume], delivery_dir=None) -> dict:
    expected_numbers = [v['number'] for v in manifest.get('volumes', [])]
    received_bytes = sum(received[n].size for n in expected_numbers if n in received)
    vault_blocks_bytes = sum(int(item['size']) for item in manifest['required'])
    old_bytes = sum(int(item['bytes']) for item in manifest.get('old_media', {}).get('objects', []))
    manifest_path = Path(delivery_dir) / 'delivery.json' if delivery_dir else None
    manifest_bytes = manifest_path.stat().st_size if manifest_path and manifest_path.exists() else 0
    return {
        'staging_volumes_bytes': received_bytes,
        'vault_blocks_bytes': vault_blocks_bytes,
        'old_media_bytes': old_bytes,
        'manifest_bytes': manifest_bytes,
        # 恢复期间收到的卷副本与物化块仓同时存在的保守峰值口径。
        'projected_peak_new_bytes': received_bytes + vault_blocks_bytes + manifest_bytes,
    }


def verify_delivery(delivery_dir, old_media_dir=None, incoming_dir=None):
    """核验交付清单的全部必需引用，返回结构化报告（不抛“未就绪”异常）。"""
    delivery_dir = Path(delivery_dir)
    manifest = load_manifest(delivery_dir)
    old = load_old_media(old_media_dir) if old_media_dir else OldMedia(root=Path('.'), entries=[])

    volume_dir = incoming_dir or delivery_dir
    received = collect_volumes(volume_dir)
    expected = {v['number']: v for v in manifest.get('volumes', [])}
    missing_volumes = sorted(n for n in expected if n not in received)

    volume_block_index: dict[str, tuple[int, Volume]] = {}
    volume_checks = []
    for number, record in sorted(expected.items()):
        volume = received.get(number)
        problems = []
        if volume is None:
            problems.append('卷未到达')
        else:
            if volume.delivery_id != manifest['delivery_id']:
                problems.append('交付标识不一致')
            header_digests = [e['digest'] for e in volume.entries]
            if header_digests != record['blocks']:
                problems.append('卷索引块列表与清单不一致')
            if volume.size != record['bytes']:
                problems.append(f"卷文件大小 {volume.size} != 清单 {record['bytes']}")
            for digest in header_digests:
                volume_block_index.setdefault(digest, (number, volume))
        volume_checks.append({'number': number, 'file': record['file'],
                              'received': volume is not None, 'problems': problems})

    objects_report = []
    unresolved: dict[str, dict] = {}
    verified_blocks = 0
    required_blocks = len(manifest['required'])

    def mark_unresolved(digest, size, key, reason):
        item = unresolved.setdefault(digest, {'digest': digest, 'size': size,
                                              'needed_by': [], 'reason': reason})
        if key not in item['needed_by']:
            item['needed_by'].append(key)

    for obj in manifest['objects']:
        block_reports = []
        object_ok = True
        for block in obj['blocks']:
            digest = block['digest']
            size = block['size']
            state = {'digest': digest, 'size': size, 'origin': block.get('origin'),
                     'status': 'verified', 'location': None, 'reason': None}
            try:
                if block.get('origin') == 'old' and block.get('source'):
                    old.extract(block['source'], digest)
                    state['location'] = f"old-media:{block['source']['file']}#{block['source']['offset']}"
                else:
                    located = volume_block_index.get(digest)
                    if located is None:
                        raise DeltaError('卷索引中找不到该块')
                    number, volume = located
                    volume.read_block(digest)
                    state['location'] = f'volume:{number}'
            except (DeltaError, OSError) as exc:
                state['status'] = 'unresolved'
                state['reason'] = str(exc)
                object_ok = False
                reason = 'missing-volume' if digest not in volume_block_index and block.get('origin') != 'old' \
                    else 'content-or-source-error'
                mark_unresolved(digest, size, obj['key'], state['reason'] or reason)
            if state['status'] == 'verified':
                verified_blocks += 1
            block_reports.append(state)
        objects_report.append({'key': obj['key'], 'version': obj['version'],
                              'bytes': obj['bytes'], 'sha256': obj['sha256'],
                              'coverage': obj.get('coverage'),
                              'status': 'verified' if object_ok else 'incomplete',
                              'blocks': block_reports})

    received_numbers = sorted(n for n in expected if n in received)
    peak = peak_space_report(manifest, received, delivery_dir)
    report = {
        'format': 'lithvault-verification/1',
        'delivery_id': manifest['delivery_id'],
        'after': manifest['after'],
        'ready': not missing_volumes and not unresolved,
        'volumes_expected': sorted(expected),
        'volumes_received': received_numbers,
        'missing_volumes': missing_volumes,
        'volume_checks': volume_checks,
        'objects': objects_report,
        'unresolved': sorted(unresolved.values(), key=lambda u: u['digest']),
        'counts': {'required_blocks': required_blocks, 'verified_blocks': verified_blocks,
                   'objects': len(objects_report),
                   'objects_verified': sum(1 for o in objects_report if o['status'] == 'verified')},
        'peak_space': peak,
    }
    return report


# ---------------------------------------------------------------------------
# 离线恢复：核完引用后物化目标检查点为新的砾仓
# ---------------------------------------------------------------------------

def _resolve_block_data(manifest, report, old, received, volume_block_index, digest):
    """按清单记录的通道取回已核验块字节。"""
    for obj in manifest['objects']:
        for block in obj['blocks']:
            if block['digest'] != digest:
                continue
            if block.get('origin') == 'old' and block.get('source'):
                return old.extract(block['source'], digest)
    located = volume_block_index.get(digest)
    if located is None:
        raise DeliveryIncomplete(report)
    _, volume = located
    return volume.read_block(digest)


def recover_delivery(delivery_dir, old_media_dir, out_root, incoming_dir=None, *,
                     space_budget=None):
    """核验全部必需引用，通过后在 out_root 物化包含目标检查点的砾仓。"""
    delivery_dir = Path(delivery_dir)
    report = verify_delivery(delivery_dir, old_media_dir, incoming_dir)
    if not report['ready']:
        raise DeliveryIncomplete(report)
    peak = report['peak_space']
    if space_budget is not None:
        if type(space_budget) is not int or space_budget < 0:
            raise DeltaError('空间预算必须是非负整数字节数')
        if peak['projected_peak_new_bytes'] > space_budget:
            raise SpaceBudgetExceeded(peak['projected_peak_new_bytes'], space_budget)

    out = Path(out_root)
    if (out / 'catalog.sqlite3').exists():
        raise DeltaError(f'恢复目标已存在砾仓目录：{out}', 409)
    out.mkdir(parents=True, exist_ok=True)

    manifest = load_manifest(delivery_dir)
    old = load_old_media(old_media_dir) if old_media_dir else OldMedia(root=Path('.'), entries=[])
    volume_dir = incoming_dir or delivery_dir
    received = collect_volumes(volume_dir)
    volume_block_index: dict[str, tuple[int, Volume]] = {}
    for number, volume in received.items():
        for entry in volume.entries:
            volume_block_index.setdefault(entry['digest'], (number, volume))

    store = Store(Layout.at(out))
    # 先把可信块字节落到块盘（内容寻址、原子替换、写后校验）。
    for item in manifest['required']:
        data = _resolve_block_data(manifest, report, old, received,
                                  volume_block_index, item['digest'])
        store.volumes.put('primary', item['digest'], data)

    with store.catalog.session(write=True) as db:
        for item in manifest['required']:
            db.execute('INSERT OR IGNORE INTO blocks(digest,size) VALUES(?,?)',
                       (item['digest'], item['size']))
        for obj in manifest['objects']:
            signature = fingerprint([(b['digest'], b['size']) for b in obj['blocks']])
            db.execute('INSERT INTO versions(id,key,bytes,signature,deleted) VALUES(?,?,?,?,0)',
                       (obj['version'], obj['key'], obj['bytes'], signature))
            db.executemany('INSERT INTO version_blocks(version,ordinal,digest) VALUES(?,?,?)',
                           [(obj['version'], b['ordinal'], b['digest']) for b in obj['blocks']])
            db.execute('INSERT INTO heads(key,version) VALUES(?,?) '
                       'ON CONFLICT(key) DO UPDATE SET version=excluded.version',
                       (obj['key'], obj['version']))
        target = manifest['after']
        db.execute('INSERT INTO checkpoints(id,name,status) VALUES(?,?,?)',
                   (target['id'], target['name'], 'active'))
        db.executemany('INSERT INTO checkpoint_items(checkpoint,key,version) VALUES(?,?,?)',
                       [(target['id'], obj['key'], obj['version']) for obj in manifest['objects']])

    volume_bytes = sum(received[n].size for n in report['volumes_expected'] if n in received)
    observed = {
        'vault_bytes': measure_tree(out),
        'volume_bytes': volume_bytes,
        'coexist_bytes': measure_tree(out) + volume_bytes,
        'old_media_bytes': measure_tree(old_media_dir) if old_media_dir else 0,
    }
    receipt = {
        'format': RECEIPT_FORMAT,
        'delivery_id': manifest['delivery_id'],
        'delivered_at': now_iso(),
        'checkpoint': manifest['after'],
        'out': str(out),
        'objects': [{'key': o['key'], 'version': o['version'], 'bytes': o['bytes'],
                     'sha256': o['sha256'], 'status': 'verified'} for o in manifest['objects']],
        'volumes_received': report['volumes_received'],
        'blocks_required': report['counts']['required_blocks'],
        'blocks_materialized': len(manifest['required']),
        'peak_space': {**peak, 'observed': observed},
    }
    receipt_path = out / 'recovery-receipt.json'
    receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding='utf-8')
    return receipt


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------

def _data_layout(args):
    data = args.data or os.environ.get('LITHVAULT_DATA', '.lithvault')
    primary = args.primary or os.environ.get('LITHVAULT_PRIMARY')
    mirror = args.mirror or os.environ.get('LITHVAULT_MIRROR')
    return Store(Layout.at(data, primary, mirror))


def _cli_export(args):
    store = _data_layout(args)
    return store.call(export_old_media, args.checkpoint, args.out,
                      args.keys or None, physical=True)


def _cli_pack(args):
    store = _data_layout(args)
    return store.call(create_delivery, args.before, args.after,
                      args.old_media, args.out, args.cap, physical=True)


def _cli_verify(args):
    return verify_delivery(args.delivery, args.old_media, args.incoming)


def _cli_recover(args):
    return recover_delivery(args.delivery, args.old_media, args.out,
                            args.incoming, space_budget=args.space_budget)


def main(argv=None):
    parser = argparse.ArgumentParser(description='砾仓差量多卷交付与离线恢复')
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--data', help='源归档仓根目录（默认 .lithvault 或 LITHVAULT_DATA）')
    common.add_argument('--primary', help='主块盘目录（默认 仓根/primary）')
    common.add_argument('--mirror', help='镜像块盘目录（默认 仓根/mirror）')
    sub = parser.add_subparsers(dest='command', required=True)

    p_export = sub.add_parser('export-old-media', parents=[common],
                               help='导出检查点的完整对象作为旧介质')
    p_export.add_argument('--checkpoint', type=int, required=True)
    p_export.add_argument('--out', required=True)
    p_export.add_argument('--keys', nargs='*', help='只导出这些对象键（默认全部）')
    p_export.set_defaults(func=_cli_export)

    p_pack = sub.add_parser('pack', parents=[common],
                            help='规划两次检查点增量并写入多卷交付')
    p_pack.add_argument('--before', type=int, required=True)
    p_pack.add_argument('--after', type=int, required=True)
    p_pack.add_argument('--old-media', required=True, help='旧介质目录（含 old-index.json）')
    p_pack.add_argument('--out', required=True, help='交付目录（写 delivery.json 与卷）')
    p_pack.add_argument('--cap', type=int, required=True, help='每卷硬上限字节（含随卷索引）')
    p_pack.set_defaults(func=_cli_pack)

    p_verify = sub.add_parser('verify', parents=[common],
                              help='乱序收集卷并核验全部必需引用')
    p_verify.add_argument('--delivery', required=True)
    p_verify.add_argument('--old-media')
    p_verify.add_argument('--incoming', help='实际收到卷的目录（默认与 delivery 同目录）')
    p_verify.set_defaults(func=_cli_verify)

    p_recover = sub.add_parser('recover', parents=[common],
                                help='核验通过后物化目标检查点到新砾仓')
    p_recover.add_argument('--delivery', required=True)
    p_recover.add_argument('--old-media')
    p_recover.add_argument('--out', required=True)
    p_recover.add_argument('--incoming')
    p_recover.add_argument('--space-budget', type=int, default=None)
    p_recover.set_defaults(func=_cli_recover)

    args = parser.parse_args(argv)
    try:
        result = args.func(args)
    except DeliveryIncomplete as exc:
        print(json.dumps(exc.report, ensure_ascii=False, indent=2), file=sys.stdout)
        print(str(exc), file=sys.stderr)
        return 3
    except DeltaError as exc:
        print(f'错误：{exc}', file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == 'verify' and not result.get('ready'):
        return 3
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
