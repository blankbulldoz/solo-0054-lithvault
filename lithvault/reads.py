from .errors import Unavailable, VaultError
from .versioning import blocks_for, version


def valid_source(volumes, key):
    for role in ('primary', 'mirror'):
        probe = volumes.probe(role, key)
        if probe.state == 'valid':
            return role, probe.data
    raise Unavailable(f'块 {key[:12]} 没有可信副本')


def read_version(db, volumes, key, selected=None, start=0, end=None):
    entry = version(db, key, selected)
    if end is None:
        end = entry['bytes']
    if not 0 <= start <= end <= entry['bytes']:
        raise VaultError('范围必须在对象字节区间内', 416)
    if start == end:
        return entry, b''
    cursor = 0
    data = bytearray()
    for block in blocks_for(db, entry['id']):
        next_cursor = cursor + block['size']
        if cursor < end and start < next_cursor:
            _, block_data = valid_source(volumes, block['digest'])
            data.extend(block_data[max(0, start - cursor):min(block['size'], end - cursor)])
        cursor = next_cursor
    return entry, bytes(data)
