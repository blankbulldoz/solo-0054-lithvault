"""镜像计划的数据结构与盘面核验。

盘面布局沿用砾仓约定：块文件位于 ``<root>/<摘要前两位>/<完整摘要>``。
``BlockView`` 汇总单个块在两块盘上的可信状态，规划与执行共用同一套
判定，避免预览和执行各写一份口径。
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path

from .errors import PlanInputError

VALID = 'valid'          # 内容存在且校验通过
MISSING = 'missing'      # 没有文件
CORRUPT = 'corrupt'      # 文件存在但长度或摘要不符
UNREADABLE = 'unreadable'  # 疑似坏块：I/O 无法读取

_DIGEST_LEN = 64


def is_digest(value):
    return isinstance(value, str) and len(value) == _DIGEST_LEN and all(c in '0123456789abcdef' for c in value)


def block_path(root, digest):
    return Path(root) / digest[:2] / digest


def probe_block(root, digest):
    """核验单盘上的块，返回 VALID/MISSING/CORRUPT/UNREADABLE 与字节数。"""
    path = block_path(root, digest)
    try:
        with path.open('rb') as stream:
            data = stream.read()
            size = os.fstat(stream.fileno()).st_size
    except FileNotFoundError:
        return MISSING, 0
    except OSError:
        # 设备级读取失败、EIO 等都按疑似坏块处理：不能作为可信来源。
        return UNREADABLE, 0
    if len(data) != size or _sha256(data) != digest:
        return CORRUPT, size
    return VALID, size


def _sha256(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class BlockView:
    digest: str
    size: int
    primary: str          # 主盘状态
    mirror: str           # 镜像盘状态

    @property
    def on_mirror(self):
        return self.mirror == VALID


@dataclass(frozen=True)
class DiskLayout:
    """物理盘面位置。plan 与 apply 必须指向同一对目录。"""
    primary: Path
    mirror: Path

    @classmethod
    def at(cls, primary, mirror):
        left = Path(primary).expanduser().resolve()
        right = Path(mirror).expanduser().resolve()
        if left == right or left in right.parents or right in left.parents:
            raise PlanInputError('主盘和镜像盘目录必须分离')
        if not left.is_dir() or not right.is_dir():
            raise PlanInputError('主盘和镜像盘目录必须存在')
        return cls(left, right)

    def view(self, digest, size):
        primary_state, primary_size = probe_block(self.primary, digest)
        mirror_state, mirror_size = probe_block(self.mirror, digest)
        # 实际文件大小优先；登记大小只在两边都缺文件时兜底。
        observed = primary_size or mirror_size or size
        if observed != size and (primary_state == VALID or mirror_state == VALID):
            # 可信副本的实际大小与清单不符，说明清单过期，按损坏处理更安全。
            if primary_state == VALID:
                primary_state = CORRUPT
            if mirror_state == VALID:
                mirror_state = CORRUPT
        return BlockView(digest, observed, primary_state, mirror_state)

    def free_bytes(self):
        """镜像盘当前可写字节数，由 statvfs 给出。"""
        status = os.statvfs(self.mirror)
        return status.f_bavail * status.f_frsize


@dataclass(frozen=True)
class ObjectSpec:
    """值班员提交的一个候选对象及其恢复权重。"""
    oid: str
    weight: int
    blocks: tuple[str, ...]          # 去重后的块摘要，保持顺序用于报告
    sizes: dict[str, int] = field(hash=False, compare=False)

    @classmethod
    def create(cls, oid, weight, blocks, sizes):
        if not isinstance(oid, str) or not oid.strip():
            raise PlanInputError('对象标识不能为空')
        if isinstance(weight, bool) or not isinstance(weight, int) or weight <= 0:
            raise PlanInputError(f'对象 {oid} 的权重必须是正整数')
        ordered = []
        seen = set()
        for digest in blocks:
            if not is_digest(digest):
                raise PlanInputError(f'对象 {oid} 含非法块摘要')
            if digest not in seen:
                seen.add(digest)
                ordered.append(digest)
        for digest in ordered:
            size = sizes.get(digest)
            if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
                raise PlanInputError(f'块 {digest[:12]}… 缺少正整数大小')
        return cls(oid.strip(), weight, tuple(ordered), dict(sizes))


@dataclass(frozen=True)
class PlanRequest:
    objects: tuple[ObjectSpec, ...]
    budget: int                  # 本次允许新写入镜像盘的字节数（实写预算）
    exact_limit: int = 24        # 对象数不超过该值时求解精确最优
    large_threshold: int = 60    # 超过该数量视为大批对象，放宽精确求解

    @classmethod
    def create(cls, objects, budget, *, exact_limit=24, large_threshold=60):
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
            raise PlanInputError('可写字节数必须是非负整数')
        if not objects:
            raise PlanInputError('至少需要一个候选对象')
        oids = set()
        for obj in objects:
            if not isinstance(obj, ObjectSpec):
                raise PlanInputError('候选对象必须是 ObjectSpec')
            if obj.oid in oids:
                raise PlanInputError(f'对象 {obj.oid} 重复提交')
            oids.add(obj.oid)
        return cls(tuple(objects), budget, exact_limit, large_threshold)
