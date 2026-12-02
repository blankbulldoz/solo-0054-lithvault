"""镜像计划测试公共工具：在临时目录构造可控的双盘。"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile

from mirrorplan.models import DiskLayout, ObjectSpec, PlanRequest, block_path


def content(seed, size):
    base = hashlib.sha256(seed.encode()).digest()
    return (base * ((size // len(base)) + 1))[:size]


def digest_of(seed, size):
    return hashlib.sha256(content(seed, size)).hexdigest()


class Lab:
    """测试沙盘：登记块 -> 在主/镜像盘布置各种状态。"""

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.primary = self.root / 'primary'
        self.mirror = self.root / 'mirror'
        self.primary.mkdir()
        self.mirror.mkdir()
        self.sizes = {}
        self._seeds = {}

    def close(self):
        for path in self.root.rglob('*'):
            if path.is_file() and not os.access(path, os.R_OK):
                os.chmod(path, 0o600)
        self._tmp.cleanup()

    def block(self, name, size):
        digest = digest_of(name, size)
        self.sizes[digest] = size
        self._seeds[digest] = name
        return digest

    def put_primary(self, digest, state='valid'):
        good = content(self._seeds[digest], self.sizes[digest])
        path = block_path(self.primary, digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        if state == 'valid':
            path.write_bytes(good)
        elif state == 'corrupt':
            path.write_bytes(b'!' + good[1:])
        elif state == 'unreadable':
            path.write_bytes(good)
            os.chmod(path, 0o000)
        else:
            raise ValueError(state)

    def put_mirror(self, digest, state='valid'):
        good = content(self._seeds[digest], self.sizes[digest])
        path = block_path(self.mirror, digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        if state == 'valid':
            path.write_bytes(good)
        elif state == 'corrupt':
            path.write_bytes(b'?' + good[1:])
        elif state == 'unreadable':
            path.write_bytes(good)
            os.chmod(path, 0o000)
        else:
            raise ValueError(state)

    def layout(self):
        return DiskLayout.at(self.primary, self.mirror)

    def spec(self, oid, weight, digests):
        return ObjectSpec.create(oid, weight, digests, self.sizes)

    def request(self, specs, budget, **kwargs):
        return PlanRequest.create(specs, budget, **kwargs)
