from dataclasses import dataclass
from pathlib import Path
import os
import tempfile

from .errors import VaultError
from .identity import digest

BLOCK_LIMIT = 256 * 1024
OBJECT_LIMIT = 8 * 1024 * 1024
PART_LIMIT = 256
BUNDLE_LIMIT = 32 * 1024 * 1024

#: 旧布局：根目录 / 摘要前两位 / 完整摘要
LEGACY_PREFIX_LEN = 2
#: 新布局：根目录 / 摘要前四位 / 完整摘要
NEW_PREFIX_LEN = 4
HEX_DIGITS = frozenset('0123456789abcdef')


@dataclass(frozen=True)
class Layout:
    catalog: Path
    primary: Path
    mirror: Path

    @classmethod
    def at(cls, root, primary=None, mirror=None):
        root = Path(root).expanduser().resolve()
        left = Path(primary).expanduser().resolve() if primary else root / 'primary'
        right = Path(mirror).expanduser().resolve() if mirror else root / 'mirror'
        if left == right or left in right.parents or right in left.parents:
            raise VaultError('主盘和镜像盘目录必须分离')
        if root in (left, right) or left in root.parents or right in root.parents:
            raise VaultError('目录元数据目录不能位于块盘内')
        return cls(root / 'catalog.sqlite3', left, right)


@dataclass(frozen=True)
class Probe:
    state: str
    size: int = 0
    data: bytes | None = None


@dataclass(frozen=True)
class PhysicalFile:
    role: str
    digest: str
    layout: str          # 'legacy'（前两位）或 'new'（前四位）
    prefix_len: int
    path: Path
    size: int


class Volumes:
    def __init__(self, layout):
        self.roots = {'primary': layout.primary, 'mirror': layout.mirror}
        for root in self.roots.values():
            root.mkdir(parents=True, exist_ok=True)
        #: 可选的空间守卫，put 写入临时文件前回调 before_write(role, nbytes)。
        #: 迁移演练据此把每一步压在“空闲仅够两个最大块”的上限内。
        self.guard = None

    # ---------------------------------------------------------------- 路径
    def path_for(self, role, key, prefix_len):
        return self.roots[role] / key[:prefix_len] / key

    def old_path(self, role, key):
        return self.path_for(role, key, LEGACY_PREFIX_LEN)

    def new_path(self, role, key):
        return self.path_for(role, key, NEW_PREFIX_LEN)

    def path(self, role, key):
        """旧布局（前两位）路径，保留给既有运维脚本与演练直接操作。"""
        return self.old_path(role, key)

    def candidate_paths(self, role, key):
        """读取时的候选位置：新旧布局都可能有同摘要文件。"""
        return (self.old_path(role, key), self.new_path(role, key))

    # ---------------------------------------------------------------- 校验
    def probe_path(self, path, key):
        try:
            with path.open('rb') as stream:
                size = os.fstat(stream.fileno()).st_size
                data = stream.read(BLOCK_LIMIT + 1)
        except FileNotFoundError:
            return Probe('missing')
        except OSError:
            return Probe('unreadable')
        if len(data) != size or digest(data) != key:
            return Probe('corrupt', size)
        return Probe('valid', size, data)

    def probe(self, role, key):
        """汇总一个盘位上新旧两个位置的核验结果。

        任一位置字节符合摘要即视为该盘位存在可信副本；都不可信时回报最有
        信息量的状态（corrupt 优先于 unreadable 优先于 missing），与巡检口径一致。
        """
        fallback = None
        for path in self.candidate_paths(role, key):
            probe = self.probe_path(path, key)
            if probe.state == 'valid':
                return probe
            if fallback is None or _state_rank(probe.state) > _state_rank(fallback.state):
                fallback = probe
        return fallback or Probe('missing')

    # ---------------------------------------------------------------- 写入
    def put(self, role, key, data, prefix_len=LEGACY_PREFIX_LEN):
        if self.probe(role, key).state == 'valid':
            return False
        path = self.path_for(role, key, prefix_len)
        path.parent.mkdir(exist_ok=True)
        if self.guard is not None:
            self.guard.before_write(role, len(data))
        fd, name = tempfile.mkstemp(prefix='.incoming-', dir=path.parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            _fsync_directory(path.parent)
            _fsync_directory(path.parent.parent)
        finally:
            if os.path.exists(name):
                os.unlink(name)
        return True

    # ---------------------------------------------------------------- 盘点
    def scan(self, role):
        """列出该盘所有按摘要目录命名的真实块文件（新旧布局都包含）。"""
        root = self.roots[role]
        found = []
        if not root.exists():
            return found
        for path in root.glob('*/*'):
            try:
                if not path.is_file():
                    continue
            except OSError:
                continue
            name = path.name
            if len(name) != 64 or any(c not in HEX_DIGITS for c in name):
                continue
            parent = path.parent.name
            if len(parent) == LEGACY_PREFIX_LEN and name.startswith(parent):
                layout, prefix_len = 'legacy', LEGACY_PREFIX_LEN
            elif len(parent) == NEW_PREFIX_LEN and name.startswith(parent):
                layout, prefix_len = 'new', NEW_PREFIX_LEN
            else:
                continue
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            found.append(PhysicalFile(role, name, layout, prefix_len, path, size))
        return found

    def inventory_files(self):
        return [item for role in self.roots for item in self.scan(role)]

    def inventory(self):
        """{摘要: {盘位: 该盘该摘要所有物理文件的字节合计}}。

        同一摘要在新旧位置各有一份时两份都计入——空间页按实际物理文件计数。
        """
        found = {}
        for item in self.inventory_files():
            copies = found.setdefault(item.digest, {})
            copies[item.role] = copies.get(item.role, 0) + item.size
        return found

    def layout_usage(self):
        result = {}
        for role in self.roots:
            usage = {'legacy': {'files': 0, 'bytes': 0}, 'new': {'files': 0, 'bytes': 0}}
            for item in self.scan(role):
                bucket = usage[item.layout]
                bucket['files'] += 1
                bucket['bytes'] += item.size
            result[role] = usage
        return result

    def physical_bytes(self, role):
        return sum(item.size for item in self.scan(role))

    def disk_used(self, role):
        """盘上所有常规文件的字节（含 .incoming-* 临时文件），用于空间上限守卫。"""
        total = 0
        root = self.roots[role]
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                try:
                    total += os.lstat(os.path.join(dirpath, name)).st_size
                except OSError:
                    pass
        return total

    # ---------------------------------------------------------------- 删除
    def remove(self, key):
        """回收块：新旧布局、两个盘位上的所有物理副本一并移除。"""
        for role in self.roots:
            for path in self.candidate_paths(role, key):
                path.unlink(missing_ok=True)
                # 若该摘要前缀目录已空则顺手移除（O(1)，非空则保留）。
                try:
                    path.parent.rmdir()
                except OSError:
                    pass

    def prune_empty_dirs(self, role):
        """自底向上删除空的摘要前缀目录（绝不删除盘根）。"""
        root = self.roots[role]
        if not root.exists():
            return
        for dirpath, _dirnames, _filenames in os.walk(root, topdown=False):
            directory = Path(dirpath)
            if directory == root:
                continue
            try:
                directory.rmdir()
            except OSError:
                pass


def _state_rank(state):
    return {'missing': 0, 'unreadable': 1, 'corrupt': 2, 'valid': 3}.get(state, 0)


def _fsync_directory(directory):
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
