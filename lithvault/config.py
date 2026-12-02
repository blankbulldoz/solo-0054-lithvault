from dataclasses import dataclass
from pathlib import Path

from .errors import VaultError

BLOCK_LIMIT = 256 * 1024
OBJECT_LIMIT = 8 * 1024 * 1024
PART_LIMIT = 256
BUNDLE_LIMIT = 32 * 1024 * 1024
UNDO_WINDOW_SECONDS = 15 * 60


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
