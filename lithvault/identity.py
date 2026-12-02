import hashlib
import json
import re
import uuid
import unicodedata

from .errors import VaultError


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(value):
    return digest(json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode())


def token():
    return uuid.uuid4().hex


def block_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{64}', value):
        raise VaultError('块摘要必须是小写 SHA-256')
    return value


def key_name(value):
    if not isinstance(value, str) or len(value) > 240 or any(unicodedata.category(c) in ('Cc', 'Cs') or c in '\\:' for c in value):
        raise VaultError('对象键含无效字符或超过 240 字符')
    if any(part in ('', '.', '..') for part in value.split('/')):
        raise VaultError('对象键必须由有效路径段组成')
    return value


def label(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 80 or not value.isprintable():
        raise VaultError('名称需要 1 至 80 个可显示字符')
    return value.strip()
