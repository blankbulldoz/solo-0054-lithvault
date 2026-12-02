from dataclasses import dataclass
import os
import tempfile

from .config import BLOCK_LIMIT
from .identity import block_id, digest


@dataclass(frozen=True)
class Probe:
    state: str
    size: int = 0
    data: bytes | None = None


class Volumes:
    def __init__(self, layout):
        self.roots = {'primary': layout.primary, 'mirror': layout.mirror}
        for root in self.roots.values():
            root.mkdir(parents=True, exist_ok=True)

    def path(self, role, key):
        return self.roots[role] / block_id(key)[:2] / key

    def probe(self, role, key):
        path = self.path(role, key)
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

    def put(self, role, key, data):
        if self.probe(role, key).state == 'valid':
            return False
        path = self.path(role, key)
        path.parent.mkdir(exist_ok=True)
        fd, name = tempfile.mkstemp(prefix='.incoming-', dir=path.parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            for directory in (path.parent, path.parent.parent):
                descriptor = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        finally:
            if os.path.exists(name):
                os.unlink(name)
        return True

    def inventory(self):
        found = {}
        for role, root in self.roots.items():
            for file in root.glob('*/*'):
                if len(file.name) == 64 and all(c in '0123456789abcdef' for c in file.name):
                    if file.parent.name == file.name[:2] and file.is_file():
                        found.setdefault(file.name, {})[role] = file.stat().st_size
        return found

    def remove(self, key):
        for role in self.roots:
            self.path(role, key).unlink(missing_ok=True)
